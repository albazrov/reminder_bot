"""Обработчик нажатия инлайн-кнопки «Принял, буду»."""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import secrets
import sqlite3
from collections import defaultdict, deque
from contextlib import AsyncExitStack
from datetime import date, datetime, timedelta, timezone
from time import monotonic
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

from aiogram import F, Dispatcher, Router
from aiogram.enums import ChatType
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
)
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestChat,
    KeyboardButtonRequestUsers,
    LinkPreviewOptions,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    WebAppInfo,
)

from .assignment_fields import AssignmentFieldResolutionError
from .commands import (
    ROLE_SERVICE_ADMIN,
    ROLE_SUPER_ADMIN,
    ROLE_USER,
    sync_user_commands,
    user_role,
)
from .admin_report import notify_admins_declined, refresh_admin_reports
from .group_send import (
    send_to_service_group,
    thread_kwargs,
)
from .logger import TRACE
from .navigation import (
    NAV_CALLBACK_ID,
    NAV_CANCEL_TEXT,
    NAV_HINT,
    NAV_HOME_TEXT,
    NAV_REMOVED_TEXT,
    NAV_TEXTS,
    ScreenMessage,
    back_callback,
    nav_keyboard,
    replaces_nav_keyboard,
)
from . import dependency_editor, reminder_edits, reminder_journal, replacement_options
from .replacement import (
    assign_replacement_batch,
    assign_replacement,
    finish_replacement,
    parse_change_args,
    person_label,
    poll_answer_choice,
    start_replacement_search,
)
from .notifier import CONFIRM_PREFIX, TELEGRAM_TEXT_LIMIT, _notify_admin
from . import readiness, schedule_editor, schedule_plan, together_approval
from .personal_reminders import personal_reminder_forecast
from .month_summary import (
    linked_assignments,
    month_summary_text,
    month_title,
    next_month,
    month_end,
    service_labels,
)
from .presentation import (
    unambiguous_contacts,
    display_name,
    format_task_assignments,
    informational_label,
    personal_schedule_lines,
    personal_reminder_header,
    person_label as assignment_person_label,
    task_assignment_names,
    task_emoji,
    task_is_informational,
)
from .ui import code as ui_code
from .service_registry import (
    ADMIN_REPORT_FIELDS,
    DEFAULT_ADMIN_REPORT_TEMPLATE,
    GENERAL_GROUP_TEMPLATE_FIELDS,
    GROUP_TEMPLATE_FIELDS,
    NO_REPLACEMENT_PREVIEW,
    PERSONAL_TEMPLATE_FIELDS,
    READINESS_PHRASES,
    ServiceRegistry,
    StaleDraftRefresh,
    StaleTogetherConfirmation,
    USER_REMINDER_BODY_LIMIT,
    USER_REMINDERS_PER_SERVICE,
    SHORT_NAME_LIMIT,
    normalize_member_name,
    validate_notification_template,
)
from .scheduler import (
    group_reminder_occurrence,
    group_reminder_period_offsets,
    group_reminder_period_status,
    periods_overlap,
    reminder_day_offset,
    reminder_occurrence,
    reminder_period_status,
)
from .services import SERVICES, normalized_name, sort_tasks_for_display
from .ui import (
    callback_text,
    clean_previous_menu as clean_previous_message,
    clean_previous_menu_by_id as clean_previous_message_by_id,
    layout_buttons,
    pair_back_help,
    nav_row,
    plain_text,
    render_screen_chunks,
    screen_text_chunks,
    send_telegram_screen,
    validate_inline_keyboard,
    visible_units,
    telegram_link,
    user_link,
)

router = Router()
PERSONAL_TASK_CACHE_TTL_SECONDS = 300


async def _answer_callback(
    callback: CallbackQuery, text: str | None = None, **kwargs
) -> None:
    normalized = callback_text(text)
    if getattr(callback, "id", None) == NAV_CALLBACK_ID:
        # Нажатие «↩️ Отмена» имитирует бот: всплывающего ответа нет,
        # поэтому предупреждения приходят обычным сообщением.
        if text and str(text).startswith(("⚠️", "❌")):
            await callback.message.notify(str(text))
        return
    if normalized is None:
        await callback.answer(**kwargs)
    else:
        await callback.answer(normalized, **kwargs)


def _status_text(text: str, icon: str) -> str:
    if text.startswith(("✅", "❌", "⚠️", "ℹ️", "⏳")):
        return text
    return f"{icon} {text}"


def _service_topic_hint(service_id: str) -> str:
    return f"🧵 Чтобы выбрать тему, отправьте в ней {ui_code(f'/here {service_id}')}."


def _telegram_text_chunks(text: str, limit: int = 4000) -> list[str]:
    chunks = []
    current = []
    current_units = 0
    for character in text:
        character_units = len(character.encode("utf-16-le")) // 2
        if current and current_units + character_units > limit:
            chunks.append("".join(current))
            current = []
            current_units = 0
        current.append(character)
        current_units += character_units
    if current:
        chunks.append("".join(current))
    return chunks or [""]


PERSONAL_ITEM_BUTTONS_PER_PAGE = 6
DEFAULT_PERSONAL_RULE = (1, "18:00")
PERSONAL_SCHEDULE_UNAVAILABLE = (
    "График сейчас не загрузился, поэтому нельзя проверить ваши задачи "
    "и включить напоминания. Попробуйте позже."
)
PERSONAL_NO_TASKS = (
    "В текущем графике нет ваших задач в этом служении, "
    "поэтому напоминать пока не о чем."
)
PERSONAL_RULES_DISABLED = (
    "Все ваши напоминания в этом служении выключены. Включите нужное "
    "в списке напоминаний служения или добавьте своё."
)
PERSONAL_PROBLEM_SHORT = {
    PERSONAL_SCHEDULE_UNAVAILABLE: "график не загрузился",
    PERSONAL_NO_TASKS: "нет ваших задач в графике",
    PERSONAL_RULES_DISABLED: "все правила выключены",
}
PERSONAL_RULE_PRESETS = (
    (1, "18:00"),
    (1, "20:00"),
    (2, "18:00"),
    (0, "08:00"),
)
UPCOMING_WEEKS = 6
# Только супер-администратор: назначение и снятие админов. Остальное по
# служению доступно и его администратору.
ADMIN_OPERATIONS = frozenset({"service_admin_add", "service_admin_remove"})
# С каких шагов сценария привязки доступна каждая кнопка навигации.
CONTACT_NAVIGATION_STEPS = {
    "tasks": {"choose_contact_person"},
    "services": {"choose_task", "choose_member"},
    "overview": {"overview", "choose_task", "choose_member"},
    "edit": {"overview"},
    "notify": {"overview"},
    "card": {"overview", "choose_member"},
    "members": {"choose_member", "member_summary"},
    "summary": {"choose_member", "member_summary"},
    "add_member": {"choose_member"},
}
# Кнопка reply-клавиатуры на шаге выбора Telegram-пользователя.
CONTACT_BACK_TEXT = "⬅️ Назад"
# Тип служебной обёртки для карточки, отправляемой после /here.
SERVICE_CARD_CHAT_TYPE = "service_card"
MEMBER_PAGE_SIZE = 5
_WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
GROUP_REMINDER_NEW_STEPS = frozenset({
    "group_reminder_new_days",
    "group_reminder_new_time",
    "group_reminder_new_text",
})


def _parse_reminder_days(text: str) -> int:
    try:
        days = int(text)
    except ValueError as exc:
        raise ValueError("Введите целое число от 0 до 6.") from exc
    if not 0 <= days <= 6:
        raise ValueError("Число дней должно быть от 0 до 6.")
    return days


def _parse_reminder_time(text: str) -> str:
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", text):
        raise ValueError("Укажите время в формате HH:MM, например 17:15.")
    return text


def _parse_period(text: str) -> tuple[date | None, date | None]:
    """«01.11.2026 27.12.2026»; «-» вместо даты — без этой границы."""
    fields = text.replace("—", " ").replace("–", " ").split()
    if len(fields) != 2:
        raise ValueError(
            "Введите две даты воскресений через пробел, например: "
            "01.11.2026 27.12.2026 («-» — без границы)."
        )
    bounds = []
    for field in fields:
        if field == "-":
            bounds.append(None)
            continue
        try:
            bounds.append(datetime.strptime(field, "%d.%m.%Y").date())
        except ValueError:
            raise ValueError(f"Не понял дату «{field}», нужно ДД.ММ.ГГГГ.") from None
    return bounds[0], bounds[1]


PERIOD_CHOICE_BASE = 100
PERIOD_STATUS_LABELS = {
    "active": "🟢 активно",
    "pending": "⏳ ещё не началось",
    "ended": "⏸ период завершён",
}


def period_text(reminder: dict, today: date, registry=None) -> str:
    """«с 01.11.2026 по 27.12.2026 · 🟢 активно» или «без ограничений»."""
    status = (
        group_reminder_period_status(registry, reminder, today)
        if registry is not None
        else reminder_period_status(reminder, today)
    )
    if status is None:
        return "без ограничений"
    bounds = []
    if reminder.get("active_from"):
        bounds.append(f"с {date.fromisoformat(reminder['active_from']):%d.%m.%Y}")
    if reminder.get("active_until"):
        bounds.append(f"по {date.fromisoformat(reminder['active_until']):%d.%m.%Y}")
    return f"{' '.join(bounds)} · {PERIOD_STATUS_LABELS[status]}"


def reminder_period_offsets(
    registry, reminder: dict, active_from: date | None, active_until: date | None,
) -> tuple[int, int]:
    return group_reminder_period_offsets(
        registry,
        {
            **reminder,
            "active_from": active_from,
            "active_until": active_until,
        },
    )


def group_reminder_ttl_text(reminder: dict, service: dict) -> str:
    reminder_ttl = reminder.get("ttl_hours")
    service_ttl = service.get("group_reminder_ttl_hours")
    if reminder_ttl is not None:
        return f"через {reminder_ttl} ч (для этого напоминания)"
    if service_ttl is not None:
        return f"через {service_ttl} ч (по умолчанию)"
    return "автоматически не удаляется"


TEMPLATE_FIELD_HELP = {
    "days": "даты, на которые остались незакрытые задачи",
    "service_name": "название служения",
    "sunday_date": "дата собрания (воскресенье)",
    "task_assignments": "задачи и ответственные",
    "week_task_assignments": "задачи служения в том же воскресном блоке; "
    "для другого дня указана дата; только на день отправки и позже",
    "informational_notes": "информационные заметки графика",
    "event_notes": "опубликованные заметки к собранию",
    "task": "задача напоминания",
    "task_responsibles": "ответственные этой задачи",
    "delivery_status": "кому включены личные уведомления",
    "confirmation_status": "ответы «Принял» / «Не смогу»",
    "month": "месяц опроса (ноябрь 2026)",
    "month_in": "месяц опроса после «в» (ноябре)",
    "deadline": "срок ответа (дд.мм чч:мм)",
    "people": "упоминания опрашиваемых",
}
GROUP_FIELDS = ("service_name", "sunday_date", "task_assignments", "week_task_assignments",
                "informational_notes", "event_notes")
REPORT_FIELDS = ("service_name", "sunday_date", "task_assignments",
                 "delivery_status", "confirmation_status")
READINESS_INTRO_HELP = ("service_name", "month", "deadline", "people")
READINESS_REMINDER_HELP = ("service_name", "month", "deadline")
READINESS_CLOSED_HELP = ("service_name", "month")
READINESS_QUESTION_HELP = ("service_name", "month", "month_in")
PLAN_TITLE_HELP = ("service_name", "month")


def template_fields_help(fields) -> str:
    """Поля шаблона — каждое с новой строки и с пояснением."""
    if not fields:
        return "Одной строкой, без полей — текст подставляется как есть."
    return "Доступные поля:\n" + "\n".join(
        f"• {{{field}}} — {TEMPLATE_FIELD_HELP[field]}" for field in fields
    )


def month_summary_label(setting: dict) -> str:
    days = setting["reminder_days"]
    when = (
        "в первое воскресенье" if days == 0
        else f"за {days} дн. до первого воскресенья"
    )
    return f"{when} в {setting['reminder_time']}"


def _rule_label(days: int, reminder_time: str) -> str:
    when = "в день служения" if days == 0 else f"за {days} дн."
    return f"{when} в {reminder_time}"


def _personal_item_pages(
    items: list[list[InlineKeyboardButton]],
    limit: int = PERSONAL_ITEM_BUTTONS_PER_PAGE,
) -> list[list[list[InlineKeyboardButton]]]:
    """Split item rows into pages without breaking a row across pages."""
    pages: list[list[list[InlineKeyboardButton]]] = [[]]
    used = 0
    for group in items:
        if pages[-1] and used + len(group) > limit:
            pages.append([])
            used = 0
        pages[-1].append(group)
        used += len(group)
    return pages


async def _persist_confirmation(context: Any, debug: logging.Logger) -> bool:
    try:
        context.state_cache.save()
    except OSError as exc:
        debug.exception("Не удалось сохранить состояние подтверждения")
        await _notify_admin(
            context.bot,
            context.admin_id,
            f"Не удалось сохранить состояние подтверждения: {exc}",
            debug,
        )
        return False
    return True


def register(dispatcher: Dispatcher, context: Any) -> None:
    """Регистрирует хэндлер, замыкая его на context."""

    interaction: logging.Logger = context.interaction_logger
    debug: logging.Logger = context.debug_logger
    admin_router = Router()
    pending_inputs: dict[int, dict[str, Any]] = {}
    team_requests = {}
    team_confirmations = {}
    pending_shares: dict[
        int, tuple[int, str, str, str | None, str | None]
    ] = {}
    pending_admin_confirmations: dict[
        tuple[int, str, int],
        tuple[str, str | None, str | None, str | None, str, str, object],
    ] = {}
    pending_task_choices: dict[str, tuple[int, str, str, str | None]] = {}
    pending_task_pages: dict[str, tuple[int, str, str, int]] = {}
    pending_contact_person_choices: dict[
        str, tuple[int, str, str, str]
    ] = {}
    pending_contact_navigation: dict[str, tuple[int, str, str]] = {}
    pending_notify_task_choices: dict[str, tuple[int, str, str | None]] = {}
    pending_dialog_pages: dict[
        str, tuple[int, str, InlineKeyboardMarkup, int, int, bool, int]
    ] = {}
    # Клавиатура навигации: shown, helpers (подсказки), back и screen
    # (кнопка «⬅️ …» и ID последнего экрана).
    nav_state: dict[int, dict[str, Any]] = {}
    system_info_requests: dict[int, object] = {}
    nav_locks: dict[int, asyncio.Lock] = {}

    async def track_reply_keyboards(make_request, bot, method):
        chat_id = replaces_nav_keyboard(method)
        if chat_id in nav_state:
            # Другая нижняя клавиатура заменила или убрала навигацию.
            nav_state[chat_id]["shown"] = False
        return await make_request(bot, method)

    async def trace_callback(handler, event, data):
        """Отладка навигации: что нажал пользователь."""
        debug.log(
            TRACE, "Нажатие %s: %s",
            getattr(getattr(event, "from_user", None), "id", None),
            getattr(event, "data", None),
        )
        return await handler(event, data)

    async def trace_message(handler, event, data):
        """Отладка навигации: команды и кнопки навигации — текстом,
        остальное — только длиной (личный текст в лог не пишется).
        Сообщение пользователя «отрывает» подсказку от экранов — со
        следующим экраном она присылается заново."""
        text = getattr(event, "text", None) or ""
        actor = getattr(getattr(event, "from_user", None), "id", None)
        chat_type = getattr(getattr(event, "chat", None), "type", None)
        if (
            chat_type == ChatType.PRIVATE
            and actor in nav_state
            and nav_state[actor].get("shown")
            and text not in NAV_TEXTS
        ):
            nav_state[actor]["hint_stale"] = True
        shown = text.split()[0] if text.startswith("/") else text if (
            text in NAV_TEXTS
        ) else (
            f"текст ({len(text)} симв.)" if text else "не текст"
        )
        debug.log(
            TRACE, "Сообщение %s: %s",
            getattr(getattr(event, "from_user", None), "id", None), shown,
        )
        return await handler(event, data)

    # На уровне диспетчера — все нажатия (и кнопки напоминаний в
    # соседнем роутере); в тестах диспетчер-заглушка — тогда admin_router.
    for observer_name, middleware in (
        ("callback_query", trace_callback), ("message", trace_message),
    ):
        observer = getattr(dispatcher, observer_name, None)
        if not callable(getattr(observer, "outer_middleware", None)):
            observer = getattr(admin_router, observer_name)
        observer.outer_middleware(middleware)

    # Отложенные привязки по @username: None — перечитать из базы.
    username_waiting: dict[str, set[str] | None] = {"names": None}
    # Последний виденный username по Telegram ID и владелец username
    # (чтобы не писать в базу на каждое сообщение).
    username_seen: dict[int, str] = {}
    username_owner: dict[str, int] = {}
    profile_generation = 0

    async def complete_username_bindings(user) -> None:
        """Человек с ожидаемым @username написал боту — привязываем его
        и сообщаем админу, который задал привязку."""
        username = getattr(user, "username", None) or ""
        user_id = getattr(user, "id", None)
        if getattr(user, "is_bot", False) or not isinstance(user_id, int):
            return
        registry = service_registry()
        if registry is None:
            return
        try:
            # Наблюдение «ID ↔ username» — только при изменении (в том
            # числе когда username вернулся к прежнему владельцу).
            nonlocal profile_generation
            if profile_generation != registry.profile_generation:
                username_owner.clear()
                username_seen.clear()
                profile_generation = registry.profile_generation
            seen = username.casefold()
            if username_seen.get(user_id) != seen or (
                seen and username_owner.get(seen) != user_id
            ):
                registry.note_seen_username(user_id, username)
                previous = username_seen.get(user_id)
                if previous and username_owner.get(previous) == user_id:
                    username_owner.pop(previous, None)
                username_seen[user_id] = seen
                if seen:
                    username_owner[seen] = user_id
            if not username:
                return
            if username_waiting["names"] is None:
                username_waiting["names"] = registry.pending_usernames()
            if username.casefold() not in username_waiting["names"]:
                return
            bindings = registry.take_username_bindings(username)
        except sqlite3.Error:
            debug.exception("Не удалось прочитать привязки по username")
            return
        username_waiting["names"].discard(username.casefold())
        for binding in bindings:
            service_id, name = binding["service_id"], binding["name"]
            try:
                # Этот Telegram уже привязан к другому имени в служении —
                # чужую привязку молча не перезаписываем.
                bound = registry.service_person(service_id, user.id)
                if bound is not None and bound["name"] != name:
                    raise ValueError(
                        f"этот Telegram уже привязан к «{bound['name']}». "
                        "Проверьте и привяжите вручную"
                    )
                if binding["task"]:
                    registry.set_responsible_contact(
                        binding["actor_id"], service_id, binding["task"],
                        name, user.id, username, from_username=True,
                        expected_membership=binding.get("membership_id", ...),
                        expected_issues=binding.get("issue_ids"),
                    )
                else:
                    registry.bind_service_member(
                        binding["actor_id"], service_id, name, user.id,
                        username, tasks=binding["tasks"], from_username=True,
                        expected_membership=binding.get("membership_id", ...),
                        expected_issues=binding.get("issue_ids"),
                    )
            except (PermissionError, ValueError, sqlite3.Error) as exc:
                debug.warning(
                    "Привязка по username не выполнена (%s): %s",
                    service_id, exc,
                )
                text = (
                    f"❌ @{username} написал(а) боту, но привязать "
                    f"«{name}» не удалось: {exc}"
                )
            else:
                actor_pending = pending_inputs.get(binding["actor_id"]) or {}
                if actor_pending.get("service_id") == service_id:
                    refresh_registered_contacts(binding["actor_id"], service_id)
                service = service_by_id(registry, service_id)
                text = (
                    f"✅ @{username} написал(а) боту — «{name}» привязан(а) "
                    + (f"к задаче «{binding['task']}»" if binding["task"]
                       else "во всех задачах")
                    + (f" · {service_label(service)}" if service else "")
                )
            try:
                await context.bot.send_message(
                    chat_id=binding["actor_id"], text=text, parse_mode=None,
                )
            except Exception:  # noqa: BLE001
                debug.warning(
                    "Не удалось сообщить о привязке по username", exc_info=True
                )

    async def username_binding_middleware(handler, event, data):
        user = getattr(event, "from_user", None) or getattr(event, "user", None)
        if user is not None:
            try:
                await complete_username_bindings(user)
            except Exception:  # noqa: BLE001
                debug.exception("Сбой отложенной привязки по username")
        return await handler(event, data)

    for observer_name in ("callback_query", "message", "poll_answer"):
        observer = getattr(dispatcher, observer_name, None)
        if not callable(getattr(observer, "outer_middleware", None)):
            observer = getattr(admin_router, observer_name)
        observer.outer_middleware(username_binding_middleware)

    session_middleware = getattr(
        getattr(getattr(context, "bot", None), "session", None),
        "middleware",
        None,
    )
    if callable(session_middleware):
        # Как в документации aiogram: bot.session.middleware(...).
        session_middleware(track_reply_keyboards)

    async def delete_quietly(chat_id: int, message_ids: list[int]) -> list[int]:
        """Удаляет сообщения; возвращает ID, которые удалить не удалось
        (уже удалённые считаются удалёнными)."""
        failed = []
        for message_id in message_ids:
            try:
                await context.bot.delete_message(
                    chat_id=chat_id, message_id=message_id
                )
            except TelegramAPIError as exc:
                text = str(exc).lower()
                if isinstance(exc, (TelegramBadRequest, TelegramForbiddenError)):
                    # Уже удалено, старше 48 часов или бот заблокирован —
                    # повтор не поможет.
                    debug.debug(
                        "Сообщение навигации %s не удалить: %s", message_id, text
                    )
                    continue
                debug.debug(
                    "Не удалось удалить сообщение навигации %s", message_id
                )
                failed.append(message_id)
        return failed

    async def drop_old_hints(
        chat_id: int, actor_id: int, keep: int | None = None
    ) -> None:
        """Удаляет сохранённые подсказки, кроме keep; неудалённые остаются
        в базе, чтобы следующая попытка (и после перезапуска) их нашла."""
        state = nav_state.get(actor_id) or {}
        known = list(dict.fromkeys([
            *state.get("helpers", []), *stored_hints(actor_id),
        ]))
        stale = [
            message_id for message_id in known
            if message_id != keep and isinstance(message_id, int)
        ]
        failed = await delete_quietly(chat_id, stale)
        # Не больше 10 неудалённых: список не растёт бесконечно.
        remaining = [
            *failed[-10:], *([keep] if isinstance(keep, int) else []),
        ]
        if state:
            state["helpers"] = remaining
        if remaining != known:
            store_hints(actor_id, remaining)

    async def show_nav_keyboard(
        target: Message, actor_id: int, *, force: bool = False
    ) -> None:
        async with nav_locks.setdefault(actor_id, asyncio.Lock()):
            await _show_nav_keyboard(target, actor_id, force=force)

    async def hide_nav_keyboard(chat_id: int, actor_id: int) -> None:
        # Показ и скрытие одного пользователя — по очереди, иначе ответы
        # Telegram могут прийти в обратном порядке и разойтись с nav_state.
        async with nav_locks.setdefault(actor_id, asyncio.Lock()):
            await _hide_nav_keyboard(chat_id, actor_id)

    def stored_hints(actor_id: int) -> list[int]:
        load = getattr(service_registry(), "get_nav_hints", None)
        try:
            return load(actor_id) if callable(load) else []
        except sqlite3.Error:
            debug.debug("Не удалось прочитать подсказки навигации", exc_info=True)
            return []

    def store_hints(actor_id: int, message_ids: list[int]) -> None:
        """ID подсказок — в базе: после перезапуска бота старая подсказка
        всё равно удаляется, а не остаётся второй в чате."""
        save = getattr(service_registry(), "set_nav_hints", None)
        if not callable(save):
            return
        try:
            save(actor_id, message_ids)
        except sqlite3.Error:
            debug.debug("Не удалось сохранить подсказки навигации", exc_info=True)

    async def _show_nav_keyboard(
        target: Message, actor_id: int, *, force: bool = False
    ) -> None:
        """force — подсказку «оторвало» сообщение пользователя: прислать
        её заново над новым экраном, старую удалить."""
        state = nav_state.setdefault(actor_id, {"shown": False, "helpers": []})
        if state["shown"] and not force:
            helpers = state.get("helpers", [])
            if len(helpers) > 1:
                # Прежнюю подсказку не удалось удалить — ещё попытка.
                await drop_old_hints(target.chat.id, actor_id, keep=helpers[-1])
            return
        try:
            hint = await target.answer(
                NAV_HINT, reply_markup=nav_keyboard(), parse_mode=None
            )
        except TelegramAPIError:
            debug.warning("Не удалось показать клавиатуру навигации %s", actor_id)
            return
        state["shown"] = True
        state["hint_stale"] = False
        state["helpers"] = [*state.get("helpers", []), hint.message_id]
        if isinstance(hint.message_id, int):
            # Сначала сохранить новую вместе со старыми: старые удаляются
            # из базы только после успешного удаления в чате.
            store_hints(actor_id, list(dict.fromkeys([
                *stored_hints(actor_id), hint.message_id,
            ])))
        await drop_old_hints(target.chat.id, actor_id, keep=hint.message_id)

    async def _hide_nav_keyboard(chat_id: int, actor_id: int) -> None:
        state = nav_state.get(actor_id)
        if state is None or not state["shown"]:
            # Клавиатуру уже заменила другая (или бот перезапущен) —
            # подсказки всё равно убрать.
            if (state or {}).get("helpers") or stored_hints(actor_id):
                await drop_old_hints(chat_id, actor_id)
            return
        try:
            removed = await context.bot.send_message(
                chat_id, NAV_REMOVED_TEXT, reply_markup=ReplyKeyboardRemove()
            )
        except TelegramAPIError:
            # Клавиатура осталась у клиента: следующий корневой экран
            # попробует убрать её снова.
            debug.warning("Не удалось убрать клавиатуру навигации %s", actor_id)
            state["shown"] = True
            return
        state["shown"] = False
        state["hint_stale"] = False
        await delete_quietly(chat_id, [removed.message_id])
        await drop_old_hints(chat_id, actor_id)
    pending_personal_actions: dict[
        str, tuple[int, str, str, str, dict[str, Any]]
    ] = {}

    dialog_locks: dict[int, asyncio.Lock] = {}
    screen_parts: dict[tuple[int, int], tuple[int, ...]] = {}
    graph_png_files: dict[int, tuple[int, float]] = {}
    graph_png_uploads: set[int] = set()

    def graph_png_file_id(actor_id: int) -> int | None:
        attachment = graph_png_files.get(actor_id)
        return attachment[0] if attachment else None

    async def delete_graph_png(actor_id: int, file_id: int) -> bool:
        try:
            deleted = await context.bot.delete_message(chat_id=actor_id, message_id=file_id)
        except TelegramAPIError as exc:
            if not (isinstance(exc, TelegramBadRequest)
                    and "message to delete not found" in str(exc).lower()):
                debug.info("Не удалось удалить PNG предпросмотра %s", file_id, exc_info=True)
                return False
        else:
            if deleted is False:
                return False
        if graph_png_file_id(actor_id) == file_id:
            graph_png_files.pop(actor_id)
        return True

    def take_screen_parts(chat_id: int, message_id: int) -> tuple[int, ...]:
        parts = screen_parts.get((chat_id, message_id), (message_id,))
        for part in parts:
            screen_parts.pop((chat_id, part), None)
        return parts

    async def clean_previous_menu_by_id(
        bot, chat_id, message_id, logger, **kwargs,
    ) -> None:
        if chat_id is None or message_id is None:
            return
        for part in take_screen_parts(chat_id, message_id):
            if graph_png_file_id(chat_id) == part:
                await delete_graph_png(chat_id, part)
            else:
                await clean_previous_message_by_id(
                    bot, chat_id, part, logger, **kwargs,
                )

    async def clean_previous_menu(message, logger, **kwargs) -> None:
        if message is None:
            return
        chat_id = getattr(getattr(message, "chat", None), "id", None)
        message_id = getattr(message, "message_id", None)
        if (chat_id, message_id) in screen_parts:
            await clean_previous_menu_by_id(
                context.bot, chat_id, message_id, logger, **kwargs,
            )
        else:
            await clean_previous_message(message, logger, **kwargs)

    async def _send_dialog(target: Message, text: str, **kwargs) -> Message | None:
        actor_id = getattr(getattr(target, "chat", None), "id", None)
        if actor_id is not None and target.chat.type == ChatType.PRIVATE:
            async with dialog_locks.setdefault(actor_id, asyncio.Lock()):
                return await _send_dialog_locked(target, text, **kwargs)
        return await _send_dialog_locked(target, text, **kwargs)

    async def _send_dialog_locked(
        target: Message,
        text: str,
        *,
        _dialog_page: int = 0,
        clean_previous: bool = True,
        **kwargs,
    ) -> Message | None:
        kwargs.pop("parse_mode", None)
        chat = getattr(target, "chat", None)
        chat_id = getattr(chat, "id", None)
        if chat_id is not None and chat.type == ChatType.PRIVATE:
            file_id = graph_png_file_id(chat_id)
            if file_id is not None and (chat_id, file_id) not in screen_parts:
                await delete_graph_png(chat_id, file_id)
        guard = kwargs.pop("_dialog_guard", None)
        fallback = kwargs.pop("_dialog_fallback", None)

        async def dialog_is_stale() -> bool:
            if guard is None or guard():
                return False
            if callable(fallback):
                await fallback()
            elif fallback:
                await target.answer(fallback, parse_mode=None)
            return True

        if await dialog_is_stale():
            return None
        kwargs.setdefault("link_preview_options", LinkPreviewOptions(is_disabled=True))
        keyboard_limit = kwargs.pop("_dialog_keyboard_limit", 6)
        columns = kwargs.pop("_dialog_max_columns", 3)
        keep_rows = kwargs.pop("_dialog_keep_rows", False)
        default_back = kwargs.pop("_dialog_default_back", None)
        add_button_icons = kwargs.pop("_dialog_add_button_icons", True)
        text_limit = kwargs.pop("_dialog_text_limit", 500)
        error_navigation = kwargs.pop("_dialog_error_navigation", True)
        markup = kwargs.pop("reply_markup", None)
        document = kwargs.pop("_dialog_document", None)
        sent_ids = kwargs.pop("_dialog_sent_ids", None)
        actor_id = getattr(getattr(target, "chat", None), "id", None)
        chat_type = getattr(getattr(target, "chat", None), "type", None)
        pending = (
            pending_inputs.get(actor_id)
            if chat_type == ChatType.PRIVATE
            else None
        )
        if (error_navigation and chat_type == ChatType.PRIVATE
                and text.lstrip().startswith(("❌", "⚠️"))
                and (markup is None or isinstance(markup, InlineKeyboardMarkup))):
            rows = (
                [list(row) for row in markup.inline_keyboard]
                if isinstance(markup, InlineKeyboardMarkup) else []
            )
            previous_back = (nav_state.get(actor_id) or {}).get("back")
            if not rows or back_callback(InlineKeyboardMarkup(inline_keyboard=rows)) is None:
                rows.append([InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data=previous_back or "menu:start",
                )])
            if not any(
                button.text == "🏠 В начало"
                for row in rows for button in row
            ):
                rows.append([InlineKeyboardButton(
                    text="🏠 В начало", callback_data="menu:start",
                )])
            markup = InlineKeyboardMarkup(inline_keyboard=rows)
        # Карточка после /here не сбрасывает листание других меню админа.
        if chat_type != SERVICE_CARD_CHAT_TYPE:
            for token, page_state in list(pending_dialog_pages.items()):
                if page_state[0] == actor_id:
                    pending_dialog_pages.pop(token, None)
        if (
            clean_previous
            and pending is not None
            and pending.get("menu_message_id") is not None
            and pending.get("menu_chat_id") is not None
        ):
            await clean_previous_menu_by_id(
                context.bot,
                pending.get("menu_chat_id"),
                pending.get("menu_message_id"),
                debug,
            )
        if isinstance(markup, InlineKeyboardMarkup):
            buttons = [
                button
                for row in markup.inline_keyboard
                for button in row
            ]
            for button in buttons if add_button_icons else ():
                label = button.text
                if not label.isdecimal() and not label.startswith(
                    (
                        "✅", "❌", "⚠️", "ℹ️", "⏳", "🟢", "🔴", "⚪",
                        "⚙️", "🔗", "👥", "👤", "📡", "🔔", "📝", "📊", "🖼",
                        "📋", "📅", "🕒", "🎤", "📖", "🍞", "🧪", "👁",
                        "⏰", "📷", "🎛️", "💻", "🎬", "🎚️", "🖥️",
                        "🍽️", "☕", "📌", "🔕",
                        "🔧", "🧹", "🔄", "⬅️", "➡️", "🏠", "✖️", "➕",
                        "➖", "🗑", "✏️", "1️⃣", "2️⃣", "3️⃣", "4️⃣",
                        "📤", "🔁", "🗓", "🧵", "🚫", "📆", "♾", "▶️", "⏸",
                        "🗳", "⏹", "⏭", "↩️", "🏁", "💬", "⬜", "☑️",
                        "🔢", "🔤", "⛔", "↔️", "📥", "🌐", "🧮", "❓",
                        "⚖️", "🏷",
                    )
                ):
                    button.text = f"📋 {label}"

            if keep_rows:
                total = sum(len(row) for row in markup.inline_keyboard)
                if total > keyboard_limit:
                    # Экран важнее лимита оформления: показать как есть
                    # (Telegram допускает до 100 кнопок) и записать в лог.
                    debug.warning(
                        "Кнопок на экране %s больше лимита %s", total,
                        keyboard_limit,
                    )
                    keyboard_limit = total
                validate_inline_keyboard(
                    markup.inline_keyboard, max_buttons=keyboard_limit, max_columns=columns
                )
            elif len(buttons) > keyboard_limit:
                pinned_buttons = [
                    button
                    for button in buttons
                    if button.text.startswith((
                        "⬅️ К ", "↩️ К ", "📅 К графику",
                        "👤 Выбрать пользователя Telegram",
                        "🏠 В начало",
                    ))
                    or (
                        back_callback(markup) is not None
                        and button.text.startswith(("❓ Справка", "❓ Помощь"))
                    )
                    or (
                        button.text == "⬅️ Назад"
                        and text.lstrip().startswith(("❌", "⚠️"))
                    )
                ]
                pageable_buttons = [
                    button for button in buttons
                    if button not in pinned_buttons
                ]
                page_size = max(
                    1,
                    min(6, keyboard_limit - len(pinned_buttons) - 2),
                )
                page_count = max(
                    1, (len(pageable_buttons) + page_size - 1) // page_size
                )
                _dialog_page = min(max(_dialog_page, 0), page_count - 1)
                page_buttons = pageable_buttons[
                    _dialog_page * page_size:(_dialog_page + 1) * page_size
                ]
                navigation = []
                for action, next_page, label in (
                    ("prev", _dialog_page - 1, "⬅️ Назад"),
                    ("next", _dialog_page + 1, "Далее ➡️"),
                ):
                    if 0 <= next_page < page_count:
                        token = secrets.token_urlsafe(8)
                        if actor_id is not None:
                            pending_dialog_pages[token] = (
                                actor_id, text, markup, next_page,
                                keyboard_limit, keep_rows, text_limit,
                            )
                        navigation.append(
                            InlineKeyboardButton(
                                text=label,
                                callback_data=f"ui_page:{token}",
                            )
                        )
                navigation = nav_row(
                    back=next(
                        (
                            button for button in navigation
                            if button.text.startswith("⬅️")
                        ),
                        None,
                    ),
                    save=next(
                        (
                            button for button in navigation
                            if button.text.endswith("➡️")
                        ),
                        None,
                    ),
                )
                # Листание — над «⬅️ К …» (решение 17, 5в): выход с экрана
                # всегда последний.
                rows = layout_buttons(page_buttons)
                if navigation:
                    rows.append(navigation)
                rows += layout_buttons(pinned_buttons) if pinned_buttons else []
                validate_inline_keyboard(rows, max_buttons=keyboard_limit)
                markup = InlineKeyboardMarkup(inline_keyboard=rows)
                text = f"{text}\n📊 Страница {_dialog_page + 1}/{page_count}"
            else:
                rows = layout_buttons(buttons)
                validate_inline_keyboard(
                    rows, max_buttons=keyboard_limit
                )
                markup = InlineKeyboardMarkup(inline_keyboard=rows)

        if isinstance(markup, InlineKeyboardMarkup):
            rows = pair_back_help(markup.inline_keyboard)
            validate_inline_keyboard(rows, max_buttons=keyboard_limit, max_columns=columns)
            markup = InlineKeyboardMarkup(inline_keyboard=rows)

        nav_actor = (
            actor_id
            if chat_type == ChatType.PRIVATE and actor_id is not None
            else None
        )
        command = (
            nav_actor is not None
            and isinstance(markup, InlineKeyboardMarkup)
            and (getattr(target, "text", None) or "").startswith("/")
        )
        command_id = getattr(target, "message_id", None) if command else None
        if not isinstance(command_id, int):
            command_id = None

        def late_command() -> bool:
            # Более поздняя команда уже показала свой экран.
            return command_id is not None and command_id < nav_state.get(
                nav_actor, {}
            ).get("last_command", 0)

        if late_command():
            return None
        if command_id is not None:
            nav_state.setdefault(
                nav_actor, {"shown": False, "helpers": []}
            )["last_command"] = command_id
        nav_back = None
        nav_action = "без изменений"
        if nav_actor is not None and isinstance(markup, InlineKeyboardMarkup):
            # Со второго уровня (есть «⬅️ …») — навигация внизу,
            # на корневых экранах она убирается.
            nav_back = back_callback(markup) or default_back
            if nav_back is not None:
                nav_action = "показать"
                await show_nav_keyboard(
                    target, nav_actor,
                    force=nav_state.get(nav_actor, {}).get("hint_stale", False),
                )
            else:
                nav_action = "убрать"
                await hide_nav_keyboard(target.chat.id, nav_actor)
        elif nav_actor in nav_state and isinstance(
            markup, (ReplyKeyboardMarkup, ReplyKeyboardRemove)
        ):
            # Своя нижняя клавиатура экрана заменяет навигацию.
            nav_state[nav_actor]["shown"] = False

        chunks = render_screen_chunks(text, limit=text_limit)
        sent_message = None
        parts = []
        completed = False
        try:
            if await dialog_is_stale():
                return None
            if document is not None:
                attachment = await context.bot.send_document(actor_id, document)
                parts.append(attachment.message_id)
                if pending_inputs.get(actor_id) is not pending:
                    return None
            for index, chunk in enumerate(chunks):
                if await dialog_is_stale():
                    return None
                sent_message = await target.answer(
                    chunk,
                    parse_mode="HTML",
                    reply_markup=(
                        markup if index == len(chunks) - 1 else None
                    ),
                    **kwargs,
                )
                parts.append(sent_message.message_id)
                if sent_ids is not None:
                    sent_ids.append(sent_message.message_id)
            if await dialog_is_stale():
                return None
            completed = True
        finally:
            if not completed:
                for part in parts:
                    await clean_previous_message_by_id(
                        context.bot, target.chat.id, part, debug
                    )
        if len(parts) > 1 and nav_actor is not None:
            group = tuple(parts)
            for part in group:
                screen_parts[(actor_id, part)] = group
        if sent_message is not None and late_command():
            # Пока отправлялся этот экран, более поздняя команда показала
            # свой — этот лишний.
            await clean_previous_menu_by_id(
                context.bot, target.chat.id, sent_message.message_id, debug
            )
            return None
        if sent_message is not None and pending is not None:
            pending["menu_message_id"] = sent_message.message_id
            pending["menu_chat_id"] = target.chat.id
        if nav_actor is not None and sent_message is not None:
            # После нового личного экрана кнопки ранее обновлённых через /here карточек устарели.
            expired_cards = refreshed_card_ids.pop(nav_actor, {})
            state = nav_state.setdefault(
                nav_actor, {"shown": False, "helpers": []}
            )
            previous_menu = state.get("screen") if (
                state.get("menu")
                or (target.chat.id, state.get("screen")) in screen_parts
            ) else None
            source_id = getattr(target, "message_id", None)
            same_source = isinstance(source_id, int) and source_id == state.get("menu_source")
            state["menu_source"] = source_id
            state["menu"] = isinstance(markup, InlineKeyboardMarkup)
            # Сразу, до await: параллельный обработчик увидит этот экран.
            state["screen"] = sent_message.message_id
            close_previous = (
                clean_previous
                and previous_menu is not None
                and (command or same_source or (target.chat.id, previous_menu) in screen_parts)
                and previous_menu != sent_message.message_id
            )
            if close_previous:
                # Экран команды заменяет прежнее меню. Удаление — после
                # отправки: два быстрых /services не оставят оба экрана.
                await clean_previous_menu_by_id(
                    context.bot, target.chat.id, previous_menu, debug
                )
            if markup is not None or not text.startswith("⏳"):
                state["back"] = nav_back
            # «⏳ Загружаю…» шаг назад не меняет: «Отмена» вернёт с прежнего
            # экрана. Итоговое сообщение без кнопок — «Отмена» ведёт в /start.
            state["screen"] = sent_message.message_id
            debug.log(
                TRACE,
                "Экран %s → %s: назад=%s, клавиатура: %s (показана: %s)",
                sent_message.message_id, nav_actor, nav_back, nav_action,
                state["shown"],
            )
            for expired in expired_cards.values():
                if expired != previous_menu or not close_previous:
                    await clean_previous_menu_by_id(context.bot, nav_actor, expired, debug)
        return sent_message

    @admin_router.callback_query(F.data.startswith("ui_page:"))
    async def on_dialog_page(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback)
            return
        _, token = callback.data.split(":", 1)
        page_state = pending_dialog_pages.pop(token, None)
        if page_state is None or page_state[0] != callback.from_user.id:
            await _answer_callback(callback, "Выбор устарел")
            return
        _, text, markup, page, keyboard_limit, keep_rows, text_limit = page_state
        await clean_previous_menu(callback.message, debug)
        await _send_dialog(
            callback.message,
            text,
            reply_markup=markup,
            _dialog_page=page,
            _dialog_keyboard_limit=keyboard_limit,
            _dialog_keep_rows=keep_rows,
            _dialog_text_limit=text_limit,
            clean_previous=False,
        )
        await _answer_callback(callback)

    def new_share_request_id() -> int:
        registry = service_registry()
        if registry is None:
            raise ValueError("Реестр служений временно недоступен.")
        return registry.next_share_request_id()

    def clear_pending_actor(actor_id: int) -> None:
        team_requests.pop(actor_id, None)
        team_confirmations.pop(actor_id, None)
        system_info_requests.pop(actor_id, None)
        pending_inputs.pop(actor_id, None)
        for token, action in list(pending_personal_actions.items()):
            if action[0] == actor_id:
                pending_personal_actions.pop(token, None)
        for token, page in list(pending_dialog_pages.items()):
            if page[0] == actor_id:
                pending_dialog_pages.pop(token, None)
        for request_id, pending in list(pending_shares.items()):
            if pending[0] == actor_id:
                pending_shares.pop(request_id, None)
        for key in list(pending_admin_confirmations):
            if key[0] == actor_id:
                pending_admin_confirmations.pop(key, None)
        for key in list(pending_task_choices):
            if pending_task_choices[key][0] == actor_id:
                pending_task_choices.pop(key, None)
        for key in list(pending_task_pages):
            if pending_task_pages[key][0] == actor_id:
                pending_task_pages.pop(key, None)
        for key in list(pending_contact_person_choices):
            if pending_contact_person_choices[key][0] == actor_id:
                pending_contact_person_choices.pop(key, None)
        for key in list(pending_contact_navigation):
            if pending_contact_navigation[key][0] == actor_id:
                pending_contact_navigation.pop(key, None)
        for key in list(pending_notify_task_choices):
            if pending_notify_task_choices[key][0] == actor_id:
                pending_notify_task_choices.pop(key, None)

    # (админ, служение) -> (чат, ID всех сообщений карточки).
    refreshed_card_ids: dict[int, dict[str, int]] = {}
    refresh_tickets: dict[tuple[int, str], object] = {}
    last_service_cards: dict[tuple[int, str], tuple[int, list[int]]] = {}

    async def clean_and_clear_pending_actor(actor_id: int, *, owns_screen=None) -> bool:
        pending = pending_inputs.get(actor_id)
        if pending is not None:
            if pending.get("operation", "").startswith("my_notifications"):
                await clean_previous_personal_menu(pending)
            else:
                await clean_previous_menu_by_id(
                    context.bot,
                    pending.get("menu_chat_id"),
                    pending.get("menu_message_id"),
                    debug,
                )
        if owns_screen is not None and not owns_screen():
            return False
        clear_pending_actor(actor_id)
        return True

    def service_registry():
        registry = getattr(context, "service_registry", None)
        if registry is None:
            return None
        return registry

    async def sync_app_menu(telegram_id, *, removed=False):
        menu = getattr(context, "app_menu", None)
        if menu is not None:
            await menu.sync(telegram_id, removed=removed)

    def is_service_admin(actor_id: int, service_id: str) -> bool:
        registry = service_registry()
        return bool(
            registry
            and (
                registry.is_super_admin(actor_id)
                or registry.is_service_admin(actor_id, service_id)
            )
        )

    def can_check_delivery(actor_id: int, service_id: str) -> bool:
        """Проверка доставки — внутри служения, когда групповой чат
        назначен: её запускает тот, кто настраивает чат."""
        if not is_service_admin(actor_id, service_id):
            return False
        service = service_by_id(service_registry(), service_id)
        return bool(service and service["group_chat_id"] is not None)
    async def require_chat_member(actor_id: int, chat_id: int) -> None:
        """Чат по ID вручную: админ служения должен сам состоять в группе
        (выбор кнопкой Telegram это гарантирует). Супер-администратор — без
        проверки."""
        registry = service_registry()
        if registry is None or registry.is_super_admin(actor_id):
            return
        try:
            chat = await context.bot.get_chat(chat_id)
            if getattr(chat, "type", None) not in {"group", "supergroup"}:
                raise PermissionError(
                    "Это не группа — привязать можно только групповой чат."
                )
            member = await context.bot.get_chat_member(chat_id, actor_id)
        except (TelegramAPIError, asyncio.TimeoutError) as exc:
            # Сбой или таймаут проверки — понятное сообщение, не падение.
            raise PermissionError(
                "Не удалось проверить, что вы состоите в этом чате, — "
                "выберите чат кнопкой."
            ) from exc
        status = getattr(member, "status", None)
        if status not in {
            "creator", "administrator", "member", "restricted",
        } or (status == "restricted" and not getattr(member, "is_member", True)):
            raise PermissionError(
                "Вы не состоите в этом чате — привязать можно только свой "
                "групповой чат."
            )

    def is_user_linked(actor_id: int) -> bool:
        """Проверяет, привязан ли пользователь хотя бы к одной задаче."""
        registry = service_registry()
        if registry is None:
            return False
        try:
            return bool(registry.list_user_services(actor_id))
        except sqlite3.Error:
            debug.exception("Ошибка при проверке привязки в /start")
            return False

    async def refresh_user_commands(telegram_id: int) -> None:
        """Обновляет меню команд пользователя после смены его роли."""
        if not callable(getattr(context.bot, "set_my_commands", None)):
            return
        await sync_user_commands(
            context.bot,
            service_registry(),
            telegram_id,
            context.admin_id,
            debug,
        )

    def service_by_id(registry: Any, service_id: str) -> dict | None:
        return next(
            (service for service in registry.list_services()
             if service["id"] == service_id),
            None,
        )

    def service_label(service: dict) -> str:
        return service["name"].upper()

    async def group_chat_title(chat_id: int | None) -> str | None:
        get_chat = getattr(context.bot, "get_chat", None)
        if chat_id is None or not callable(get_chat):
            return None
        try:
            chat = await get_chat(chat_id)
        except (TelegramAPIError, OSError, asyncio.TimeoutError):
            debug.exception("Не удалось получить название группового чата")
            return None
        return getattr(chat, "title", None) or None

    def admin_services(registry, actor_id: int) -> list[dict]:
        is_super = registry.is_super_admin(actor_id)
        return [
            service for service in registry.list_services()
            if is_super or registry.is_service_admin(actor_id, service["id"])
        ]

    def service_status(service: dict) -> str:
        return "🟢 включено" if service["enabled"] else "🔴 выключено"

    def settings_text(registry, service: dict, chat_label: str) -> str:
        service_id = service["id"]
        chat_id = service["group_chat_id"]
        reminders = registry.list_group_reminders(service_id)
        enabled_reminders = [item for item in reminders if item["enabled"]]
        if not reminders:
            reminders_status = "⚪ не настроены"
        elif len(enabled_reminders) == len(reminders):
            reminders_status = f"🟢 {len(reminders)}"
        else:
            reminders_status = (
                f"🟢 {len(enabled_reminders)} из {len(reminders)} включены"
            )
        lines = [
            f"⚙️ {service_label(service)} › Настройки · {service_status(service)}",
            "",
            f"📡 Telegram · {chat_label}",
        ]
        if chat_id is not None:
            thread_id = service.get("group_thread_id")
            lines.append(
                f"🧵 Тема · {ui_code(thread_id)}"
                if thread_id
                else f"🧵 Тема · общая ({ui_code(f'/here {service_id}')} в нужной теме — сменить)"
            )
        if service.get("max_chat_title"):
            lines.append(f"MAX · «{service['max_chat_title']}»")
        lines.extend(["", f"⏰ Напоминания групп · {reminders_status}"])
        now = datetime.now(context.timezone)
        upcoming = []
        occurrence_conflicts = []
        for item in enabled_reminders:
            try:
                occurrence = upcoming_group_reminder(registry, item, now)
            except ValueError as exc:
                occurrence_conflicts.append(str(exc))
                continue
            if occurrence is not None:
                upcoming.append((*occurrence, item))
        if upcoming:
            event_date, send_date, source_sunday, period_label, reminder = min(
                upcoming,
                    key=lambda entry: (entry[1], entry[4]["reminder_time"]),
            )
            schedule = f"{send_date:%d.%m.%Y} в {reminder['reminder_time']}"
            if period_label is None:
                schedule += f" (собрание {event_date:%d.%m.%Y})"
            if not service["enabled"]:
                lines.append(
                    f"⚠️ Отправка не выполняется: служение выключено "
                    f"· по расписанию {schedule}"
                )
            elif chat_id is None and not service.get("max_chat_id"):
                lines.append(
                    f"⚠️ Отправка не выполняется: не задан групповой чат "
                    f"· по расписанию {schedule}"
                )
            else:
                lines.append(f"✉️ Ближайшая отправка · {schedule}")
            if period_label is not None:
                lines.append(f"📆 Период · {period_label}")
        if occurrence_conflicts:
            lines.extend([
                "",
                "⚠️ Не удалось определить отправку: "
                + " ".join(dict.fromkeys(occurrence_conflicts)),
                "Проверьте указанные утверждённые графики или измените "
                "период напоминания.",
            ])
        personal_templates = service["personal_templates"]
        admins = registry.list_service_admin_details(service_id)
        admin_names = registry.service_admin_display_names(service_id)
        admin_links = [
            user_link(item["telegram_id"], (
                admin_names.get(item["telegram_id"])
                or (f"@{item['username']}" if item["username"] else "Имя неизвестно")
            ))
            for item in admins
        ]
        lines.extend(["", f"👤 Администраторы · {len(admins) or '⚪ не назначены'}"])
        if admin_links:
            lines.append(", ".join(admin_links))
        lines.extend(
            [
                "📝 Шаблон по умолчанию · "
                + ("🟢 свой" if service["group_template"] else "⚪ встроенный"),
                "📝 Личные шаблоны · "
                + (
                    f"🟢 {len(personal_templates)}"
                    if personal_templates
                    else "⚪ не заданы"
                ),
            ]
        )
        return "\n".join(lines)

    def ordered_services(services: list[dict]) -> list[dict]:
        service_rank = {
            service.id: index for index, service in enumerate(SERVICES)
        }
        return sorted(
            services,
            key=lambda service: service_rank.get(
                service["id"], len(service_rank)
            ),
        )

    def service_selection_keyboard(
        services: list[dict],
        operation: str,
    ) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=(
                            f"{'🟢' if service['enabled'] else '🔴'} "
                            f"{service_label(service)}"
                        ),
                        callback_data=f"service:{operation}:{service['id']}",
                    )
                ]
                for service in ordered_services(services)
            ]
        )

    async def request_service_input(
        message: Message,
        operation: str,
        service_id: str | None = None,
        actor_id: int | None = None,
    ) -> None:
        registry = service_registry()
        if registry is None:
            await _send_dialog(message, "Реестр настроек служений недоступен. "
                "Попробуйте позже или сообщите супер-администратору.",
                parse_mode=None,
            )
            return
        if actor_id is None:
            actor_id = message.from_user.id
        try:
            if service_id:
                service = service_by_id(registry, service_id)
                if service is None:
                    raise ValueError("Служение не найдено.")
                if operation == "service_settings":
                    await send_service_card(message, actor_id, service)
                    return
                if operation in ADMIN_OPERATIONS:
                    if not registry.is_super_admin(actor_id):
                        raise PermissionError(
                            "Назначать и снимать администраторов может только "
                            "супер-администратор."
                        )
                elif not is_service_admin(actor_id, service_id):
                    raise PermissionError(
                        "Настройки доступны только администратору этого служения."
                    )
                if operation == "service_admin_add":
                    await offer_user_selection(
                        message, actor_id, service_id
                    )
                    return
                await ask_for_service_parameters(
                    message,
                    actor_id,
                    operation,
                    service_id,
                    service_label(service),
                )
                return

            is_super_admin = registry.is_super_admin(actor_id)
            services = registry.list_services()
            if operation in ADMIN_OPERATIONS:
                if not is_super_admin:
                    raise PermissionError(
                        "Назначать и снимать администраторов может только "
                        "супер-администратор."
                    )
            else:
                # Остальное — админу своих служений.
                services = [
                    item for item in services
                    if is_super_admin
                    or registry.is_service_admin(actor_id, item["id"])
                ]
                if not services:
                    raise PermissionError(
                        "У вас нет прав администратора ни для одного служения."
                    )
        except (PermissionError, ValueError) as exc:
            await _send_dialog(message, _status_text(str(exc), "❌"), parse_mode=None)
            return
        except sqlite3.Error:
            debug.exception("Не удалось загрузить список служений")
            await _send_dialog(message, "Не удалось загрузить список служений.", parse_mode=None
            )
            return

        keyboard = service_selection_keyboard(services, operation)
        descriptions = {
            "service_admin_add": "ℹ️ Выберите служение для назначения администратора.",
            "service_admin_remove": "ℹ️ Выберите служение для снятия администратора.",
            "service_chat": "ℹ️ Выберите служение для настройки группового чата.",
            "service_contact": "ℹ️ Выберите служение для привязки ответственных.",
            "service_sync": "ℹ️ Выберите служение для сверки привязок.",
            "service_notify": "ℹ️ Выберите служение для настройки уведомлений.",
        }
        await _send_dialog(message, descriptions[operation],
            reply_markup=keyboard,
            parse_mode=None,
            _dialog_keyboard_limit=8,
        )

    async def ask_for_service_parameters(
        message: Message,
        actor_id: int,
        operation: str,
        service_id: str,
        label: str,
        *,
        notify_task: str | None = None,
        notify_issue_id: int | None = None,
        notify_scoped: bool = False,
        notify_no_tasks: bool = False,
        open_reminders: bool = False,
    ) -> None:
        if operation == "service_chat":
            pending_inputs[actor_id] = {
                "operation": "service_chat",
                "service_id": service_id,
                "step": "await_chat",
            }
            request_id = new_share_request_id()
            pending_shares[request_id] = (
                actor_id, "service_chat", service_id, None, None
            )
            keyboard = ReplyKeyboardMarkup(
                keyboard=[
                    [
                        KeyboardButton(
                            text="📡 Выбрать групповой чат",
                            request_chat=KeyboardButtonRequestChat(
                                request_id=request_id,
                                chat_is_channel=False,
                                bot_is_member=True,
                                request_title=True,
                                request_username=True,
                            ),
                        )
                    ],
                    [KeyboardButton(text=CONTACT_BACK_TEXT)],
                ],
                resize_keyboard=True,
                one_time_keyboard=True,
            )
            await _send_dialog(message, f"ℹ️ {label}: нажмите кнопку и выберите группу, в которой "
                "бот уже состоит. После выбора служение будет включено. "
                f"«{CONTACT_BACK_TEXT}» — вернуться к настройке чата.",
                reply_markup=keyboard,
                parse_mode=None,
            )
            return

        registry = service_registry()
        if registry is None:
            await _send_dialog(message, "Реестр настроек служений недоступен.", parse_mode=None
            )
            return
        prompts = {
            "service_admin_add": (
                f"ℹ️ {label}: выберите пользователя кнопкой Telegram."
            ),
            "service_admin_remove": (
                f"ℹ️ {label}: введите Telegram ID администратора, которого "
                "нужно снять."
            ),
            "service_chat": (
                f"ℹ️ {label}: выберите групповой чат кнопкой Telegram."
            ),
            "service_contact": f"ℹ️ {label}: выберите или добавьте задачу.",
            "service_notify": (
                f"ℹ️ {label}: за сколько дней до воскресенья отправлять "
                "напоминание? Введите число от 0 до 6."
            ),
        }
        if operation == "service_notify":
            service = service_by_id(registry, service_id)
            if service is None:
                raise ValueError("Служение не найдено.")
            pending_inputs[actor_id] = {
                "operation": operation,
                "service_id": service_id,
                "session_id": secrets.token_urlsafe(9),
                "step": "menu",
                "notify_scoped": notify_scoped,
                "notify_task": notify_task,
                "notify_issue_id": notify_issue_id,
                "notify_no_tasks": notify_no_tasks,
                "reminder_days": service["reminder_days"],
                "reminder_time": service["reminder_time"],
                "group_template": service["group_template"],
                "admin_report_template": service.get("admin_report_template"),
                "personal_templates": dict(
                    service["personal_templates"] if service else {}
                ),
            }
            if open_reminders:
                await show_reminder_rules_menu(message, actor_id, service_id)
            else:
                await show_notification_settings_menu(
                    message, actor_id, service_id
                )
            return
        elif operation == "service_admin_remove":
            pending_inputs[actor_id] = {
                "operation": operation,
                "service_id": service_id,
                "step": "text",
            }
        elif operation in {"service_contact", "service_sync"}:
            pending_inputs[actor_id] = {
                "operation": "service_contact",
                "service_id": service_id,
                "session_id": secrets.token_urlsafe(9),
                "step": "choose_task",
            }
            if operation == "service_sync":
                await _send_dialog(message, f"⏳ {label}: загружаю и проверяю актуальный график...",
                    parse_mode=None,
                )
            await offer_contact_overview(
                message, actor_id, service_id,
                force_reload=operation == "service_sync",
                members_first=operation == "service_contact",
            )
            return
        await _send_dialog(message, prompts[operation], parse_mode=None)

    async def run_registry_command(
        message: Message,
        operation,
        reply_markup: InlineKeyboardMarkup | None = None,
        success_icon: str | None = "✅",
        keyboard_limit: int = 6,
    ) -> None:
        if (
            not message.from_user
            or message.chat.type != ChatType.PRIVATE
        ):
            return
        await clean_and_clear_pending_actor(message.from_user.id)
        if service_registry() is None:
            await _send_dialog(message, "Реестр настроек служений недоступен. "
                "Попробуйте позже или сообщите супер-администратору.",
                parse_mode=None,
            )
            return
        try:
            response = operation(message.from_user.id)
        except (PermissionError, ValueError) as exc:
            await _send_dialog(message, _status_text(str(exc), "❌"), parse_mode=None)
            return
        except sqlite3.Error:
            debug.exception("Ошибка выполнения команды управления служениями")
            await _send_dialog(message, "Не удалось выполнить команду из-за ошибки базы настроек.",
                parse_mode=None,
            )
            return
        formatted_response = (
            _status_text(response, success_icon)
            if success_icon is not None
            else response
        )
        chunks = _telegram_text_chunks(formatted_response)
        for index, chunk in enumerate(chunks):
            await _send_dialog(message, chunk,
                parse_mode=None,
                reply_markup=reply_markup if index == len(chunks) - 1 else None,
                _dialog_keyboard_limit=keyboard_limit,
            )

    def service_card_keyboard(service_id: str, *, show_list: bool) -> InlineKeyboardMarkup:
        rows = [
            [
                InlineKeyboardButton(text="👥 Команда", callback_data=f"service:service_contact:{service_id}"),
                InlineKeyboardButton(text="📅 График", callback_data=f"rdy:month:{service_id}"),
            ],
            [
                InlineKeyboardButton(text="📋 Задачи", callback_data=f"svc_tasks:open:{service_id}"),
                InlineKeyboardButton(text="🔔 Напомнить", callback_data=f"service:service_reminders:{service_id}"),
            ],
            [
                InlineKeyboardButton(text="⚙️ Настройки", callback_data=f"service:service_setup:{service_id}"),
                InlineKeyboardButton(text="? Справка", callback_data=f"service:service_help:{service_id}"),
            ],
        ]
        if show_list:
            rows.append([InlineKeyboardButton(
                text="⬅️ К списку служений", callback_data="service:back_to_services:list",
            )])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def service_setup_keyboard(
        service_id: str, actor_id: int
    ) -> InlineKeyboardMarkup:
        """«⚙️ Настройки» служения: групповой чат, у супер-администратора —
        назначение и снятие админов."""
        registry = service_registry()
        items = [("📡 Групповой чат", "service_chat")]
        if service_id == "assembly":
            items.append(("📝 Заметки к собранию", "event_notes"))
        if registry and registry.is_super_admin(actor_id):
            items += [
                ("👤 Назначить админа", "service_admin_add"),
                ("➖ Снять админа", "service_admin_remove"),
            ]
        rows = [
            [InlineKeyboardButton(
                text=label,
                callback_data=(
                    "evn:home" if operation == "event_notes"
                    else f"service:{operation}:{service_id}"
                ),
            )]
            for label, operation in items
        ]
        if registry and registry.is_super_admin(actor_id):
            rows.append([InlineKeyboardButton(
                text="✏️ Имена администраторов",
                callback_data=f"admin_name:list:{service_id}",
            )])
            rows.append([InlineKeyboardButton(
                text="⛔ Отключить служение",
                callback_data=f"service:service_chat_disable:{service_id}",
            )])
        rows.append([InlineKeyboardButton(
            text="⬅️ К служению",
            callback_data=f"service:service_settings:{service_id}",
        )])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def show_service_setup(
        message: Message, actor_id: int, service: dict, notice: str = "",
    ) -> None:
        registry = service_registry()
        pending = {"operation": "service_setup", "service_id": service["id"]}
        pending_inputs[actor_id] = pending
        chat_label = "⚪ не задан"
        chat_id = service.get("group_chat_id")
        if chat_id is not None:
            chat_label = ui_code(chat_id)
            get_chat = getattr(context.bot, "get_chat", None)
            if callable(get_chat):
                try:
                    chat = await get_chat(chat_id)
                except (TelegramAPIError, OSError, asyncio.TimeoutError):
                    debug.exception("Не удалось прочитать название чата служения")
                else:
                    title = getattr(chat, "title", None) or "Групповой чат"
                    username = getattr(chat, "username", None)
                    invite = getattr(chat, "invite_link", None)
                    url = f"https://t.me/{username}" if username else invite
                    link = telegram_link(url, title) if isinstance(url, str) else title
                    chat_label = f"«{link}»"
            if pending_inputs.get(actor_id) is not pending:
                debug.debug("Экран настроек служения сменился во время чтения чата")
                return
            if not is_service_admin(actor_id, service["id"]):
                raise PermissionError("Недостаточно прав.")
            service = registry.get_service(service["id"])
            if service is None or service.get("group_chat_id") != chat_id:
                raise ValueError("Настройки изменились. Откройте их заново.")

        def owns_settings():
            if pending_inputs.get(actor_id) is not pending or not is_service_admin(actor_id, service["id"]):
                return False
            latest = registry.get_service(service["id"])
            return latest is not None and latest.get("group_chat_id") == chat_id and (
                latest.get("max_chat_id") == service.get("max_chat_id")
            )

        await _send_dialog(
            message,
            settings_text(registry, service, chat_label)
            + (f"\n\n{notice}" if notice else ""),
            reply_markup=service_setup_keyboard(service["id"], actor_id),
            _dialog_guard=owns_settings,
            parse_mode=None, _dialog_text_limit=2000,
        )

    @admin_router.callback_query(F.data.startswith("admin_name:"))
    async def on_admin_name(callback: CallbackQuery) -> None:
        if not callback.from_user or not callback.message or (
            callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback)
            return
        actor_id = callback.from_user.id
        registry = service_registry()
        if not registry or not registry.is_super_admin(actor_id):
            await _answer_callback(callback, "❌ Недостаточно прав.")
            return
        parts = (callback.data or "").split(":")
        if len(parts) not in (3, 4):
            await _answer_callback(callback, "⚠️ Экран устарел.")
            return
        action, service_id = parts[1:3]
        service = registry.get_service(service_id)
        if service is None:
            await _answer_callback(callback, "⚠️ Служение не найдено.")
            return
        admins = registry.list_service_admin_details(service_id)
        names = registry.service_admin_display_names(service_id)
        if action == "list" and len(parts) == 3:
            token = secrets.token_urlsafe(6)
            pending_inputs[actor_id] = {
                "operation": "service_admin_name_menu", "service_id": service_id,
                "token": token, "admin_ids": [admin["telegram_id"] for admin in admins],
            }
            rows = [[InlineKeyboardButton(
                text=(names.get(admin["telegram_id"])
                      or (f"@{admin['username']}" if admin["username"] else "Имя неизвестно"))[:60],
                callback_data=f"admin_name:edit:{service_id}:{token}.{index}",
            )] for index, admin in enumerate(admins)]
            rows.append([InlineKeyboardButton(
                text="⬅️ К настройкам", callback_data=f"service:service_setup:{service_id}",
            )])
            await _send_dialog(
                callback.message,
                "✏️ Выберите администратора, чтобы изменить его имя."
                if admins else "⚪ Администраторы не назначены.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                parse_mode=None,
            )
        elif action == "edit" and len(parts) == 4:
            token, separator, index = parts[3].partition(".")
            pending = pending_inputs.get(actor_id) or {}
            ids = pending.get("admin_ids", [])
            if (
                not separator or not index.isdigit() or int(index) >= len(ids)
                or pending.get("operation") != "service_admin_name_menu"
                or pending.get("service_id") != service_id
                or pending.get("token") != token
                or not any(item["telegram_id"] == ids[int(index)] for item in admins)
            ):
                await _answer_callback(callback, "⚠️ Экран устарел.")
                return
            pending_inputs[actor_id] = {
                "operation": "service_admin_name", "service_id": service_id,
                "telegram_id": ids[int(index)],
            }
            await _send_dialog(
                callback.message, "✏️ Введите имя администратора (до 100 символов).",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text="⬅️ К администраторам",
                        callback_data=f"admin_name:list:{service_id}",
                    )
                ]]), parse_mode=None,
            )
        else:
            await _answer_callback(callback, "⚠️ Экран устарел.")
            return
        await _answer_callback(callback)

    async def ask_service_disable(
        message: Message, actor_id: int, service_id: str,
        *, group_chat_id: int | None = None,
    ) -> None:
        registry = service_registry()
        if not registry.is_super_admin(actor_id):
            raise PermissionError("Отключить служение может только суперадминистратор.")
        service = service_by_id(registry, service_id)
        if service is None:
            raise ValueError("Служение не найдено.")
        token = secrets.token_urlsafe(8)
        pending_inputs[actor_id] = {
            "operation": "service_disable", "service_id": service_id, "token": token,
            "group_chat_id": group_chat_id,
        }
        await _send_dialog(
            message,
            f"⛔ {service_label(service)} › Настройки › Отключение\n\n"
            "Отключить служение? Напоминания будут остановлены. "
            "Графики и привязки сохранятся. "
            + ("Чат будет изменён на указанный в команде." if group_chat_id is not None
               else "Групповой чат не изменится."),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text="⛔ Да, отключить", callback_data=f"disable:{service_id}:{token}",
                )],
                [InlineKeyboardButton(
                    text="⬅️ К настройкам", callback_data=f"service:service_setup:{service_id}",
                )],
            ]),
            parse_mode=None, _dialog_text_limit=1000,
        )

    @admin_router.callback_query(F.data.startswith("disable:"))
    async def on_service_disable(callback: CallbackQuery) -> None:
        if not callback.from_user or not callback.message or (
            callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback)
            return
        parts = (callback.data or "").split(":")
        actor_id = callback.from_user.id
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        if registry is None:
            await _answer_callback(callback, "❌ Реестр служений недоступен.")
            return
        try:
            if not registry.is_super_admin(actor_id):
                raise PermissionError("Недостаточно прав.")
            if len(parts) != 3 or pending is None or (
                pending.get("operation"), pending.get("service_id"), pending.get("token")
            ) != ("service_disable", parts[1], parts[2]):
                await _answer_callback(callback, "⚠️ Подтверждение устарело.")
                return
            if pending.get("group_chat_id") is not None:
                registry.set_group_chat(
                    actor_id, parts[1], pending["group_chat_id"], enabled=False,
                )
                if parts[1] == "assembly":
                    context.group_chat_id = pending["group_chat_id"]
            else:
                registry.set_service_enabled(actor_id, parts[1], False)
            pending["operation"] = "service_disabled"
            await clean_and_clear_pending_actor(actor_id)
            await show_service_setup(
                callback.message, actor_id, registry.get_service(parts[1]),
                "✅ Служение отключено. Сохранённые данные не изменены.",
            )
        except (ValueError, PermissionError) as exc:
            await _answer_callback(callback, f"❌ {exc}")
            return
        except sqlite3.Error:
            debug.exception("Ошибка отключения служения или обновления настроек")
            await _answer_callback(callback, "❌ Ошибка базы данных. Откройте настройки заново.")
            return
        await _answer_callback(callback)

    SERVICE_HELP = (
        "? Справка · Карточка служения\n\n"
        "👥 Команда — участники служения, их Telegram, задачи, дни и число "
        "служений в месяц.\n\n"
        "«🗓 По датам графика» — кто служит в ближайшие даты.\n\n"
        "📅 График — даты, задачи и участники, замены и загрузка "
        "с Яндекс Диска с подтверждением.\n\n"
        "За кнопкой «🗳 Опрос» — составить, править и утвердить график, "
        "настройки опроса и тексты для сообщений в чат.\n\n"
        "📋 Задачи — сколько ответственных требуется, дни задач, "
        "задачи «в одну неделю» и настройки напоминаний конкретной задачи.\n\n"
        "🔔 Напомнить — выбрать общие напоминания служения или напоминания "
        "конкретной задачи.\n\n"
        "⚙️ Настройки — групповые чаты, проверка доставки, ближайшая отправка, "
        "администраторы и шаблоны. Супер-администратор может назначать и "
        "снимать администраторов и отключать служение."
    )

    def plan_version(plan: dict | None) -> str:
        """Версия графика месяца: рабочая и утверждённая копии."""
        return ServiceRegistry.schedule_plan_version(plan)

    def excel_months() -> list[tuple[int, int]]:
        """Месяцы экрана «📊 График Excel»: текущий и следующий."""
        today = datetime.now(context.timezone).date()
        following = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
        return [(today.year, today.month), (following.year, following.month)]

    def graph_months(today: date | None = None) -> list[tuple[int, int]]:
        """Месяцы сохранённого графика по местному времени бота."""
        today = today or datetime.now(context.timezone).date()
        current = (today.year, today.month)
        following = next_month(*current)
        return [current, following, next_month(*following)]

    def graph_month(value, today=None):
        return next((
            date(year, number, 1) for year, number in graph_months(today)
            if value == f"{year:04d}{number:02d}"
        ), None)

    def editor_rows(message, service_id, month, *, team=False):
        url = getattr(context, "report_url", None)
        if not (url and message.chat.type == ChatType.PRIVATE
                and graph_month(month.replace("-", "")) and is_service_admin(message.chat.id, service_id)
                and (service_registry().get_service(service_id) or {}).get("enabled")):
            return []
        query = urlencode({"service": service_id, "month": month})
        enabled = getattr(context, "team_enabled", False)
        editor = f"{url}editor?{query}" + ("&team=1" if enabled else "")
        rows = [[InlineKeyboardButton(
            text="🌐 Редактирование графика" if team else "🌐 Открыть редактор графика",
            web_app=WebAppInfo(url=editor),
        )]]
        if team:
            rows.append([InlineKeyboardButton(
                text="⚙️ Параметры графика", web_app=WebAppInfo(url=editor + "&panel=settings"),
            )])
            if enabled:
                rows[-1].append(InlineKeyboardButton(
                    text="👥 Команда", web_app=WebAppInfo(url=f"{url}team?{query}"),
                ))
        return rows

    def approval_details(registry, service, draft, current):
        service_id = service["id"]
        lines = []
        if current and current.get("approved") is not None:
            people = registry.readiness_people(service_id)
            if draft.get("editor_draft"):
                draft = schedule_editor._draft_view(draft, people)
            try:
                changes = schedule_plan.approval_assignment_changes(registry, current, draft, people)
            except AssignmentFieldResolutionError:
                changes = ["⚠️ Не удалось сравнить графики из-за неоднозначной замены "
                           "в действующем графике. Проверьте новый график целиком."]
            else:
                changes += schedule_plan.approval_window_changes(current, draft, people)
            lines += ["Изменения относительно действующего графика с заменами",
                      *(changes or ["Назначения не изменились."]), ""]
        common = schedule_plan.common_message(
            service, draft["month"], registry.get_readiness_settings(service_id),
        )
        lines += [
            "Общее сообщение для отправки в чат", common or "Не задано.", "",
            "График станет действующим для напоминаний. Отправка в чат — отдельным шагом.",
            "Уже отправленные напоминания могут обновиться автоматически по своим настройкам.",
        ]
        return lines

    def offer_publication(service, plan):
        service_id = service["id"]
        month = plan["month"].replace("-", "")
        lines, rows = [], []
        if service.get("group_chat_id") or service.get("max_chat_id"):
            lines.append("Отправить в чат служения?")
            statuses = schedule_editor.publication_status(service_registry(), service, plan["month"], plan)
            for field, title in (("telegram", "Telegram"), ("max", "MAX")):
                if statuses[field]:
                    chat = (service.get("max_chat_title") if field == "max" else None) or service["name"]
                    lines.append(f"{title} · {chat} — {statuses[field].lower()}")
            rows.append([publication_button(
                "📤 Подготовить отправку", "review", service_id, f"{month}.{plan_version(plan)[:12]}",
            )])
        else:
            lines.append("Чат служения не назначен. Настройте чат, чтобы отправить график.")
            rows.append([InlineKeyboardButton(
                text="⚙️ Настроить чат", callback_data=f"service:service_chat:{service_id}",
            )])
        rows.append([readiness_button("Не отправлять", "month", service_id, f"{month}.0")])
        return lines, rows

    def plan_source_line(plan: dict | None) -> str:
        """Откуда напоминания месяца (решение 15)."""
        if plan is None:
            return (
                "⚪ график в БД бота не утверждён — напоминания приостановлены"
            )
        if plan["approved"] is None:
            return "📝 черновик не утверждён — напоминания приостановлены"
        when = readiness.local_text(plan["approved_at"], context.timezone)
        source = schedule_plan.plan_source_mode(plan)
        if source == "excel":
            return (
                f"📥 график из Excel утверждён {when} — напоминания "
                "по графику в боте"
            )
        if source == "auto":
            return (
                f"🧮 график без опроса утверждён {when} — напоминания "
                "по графику в боте"
            )
        return f"✅ по опросу, утверждён {when} — напоминания по графику бота"

    async def show_excel_schedule(
        message: Message, actor_id: int, service: dict,
        notice: str | None = None,
        *, publication_month: str | None = None, owns_screen=None,
    ) -> None:
        """Выбор листа Excel, сверка привязок и отправка после импорта."""
        registry = service_registry()
        service_id = service["id"]
        lines = [f"📥 {service_label(service)} › График › Загрузить с диска", ""]
        month_buttons = []
        imported_plan = None
        months = [tuple(map(int, publication_month.split("-")))] if publication_month else excel_months()
        for year, month in months:
            key = f"{year:04d}-{month:02d}"
            plan = registry.get_schedule_plan(service_id, key)
            if key == publication_month:
                imported_plan = plan
            title = month_title(year, month)
            lines.append(f"🗓 {title}: {plan_source_line(plan)}")
            month_buttons.append(InlineKeyboardButton(
                text=title.split()[0].capitalize(),
                callback_data=f"xls:load:{service_id}:{year:04d}{month:02d}",
            ))
        rows = [] if publication_month else [month_buttons]
        if not publication_month:
            lines += ["", "Выберите месяц, чтобы прочитать лист Excel и проверить график."]
        if notice:
            lines = [notice, ""] + lines
        help_arg = publication_month.replace("-", "") if publication_month else "-"
        can_publish = imported_plan and imported_plan["approved"] and imported_plan["source"] == "excel"
        if can_publish:
            # Callback acknowledgement and menu cleanup can yield to another admin.
            service = registry.get_service(service_id)
        if can_publish and service and service.get("enabled", True):
            question, choices = offer_publication(service, imported_plan)
            lines += ["", *question]
            rows += editor_rows(message, service_id, publication_month) + choices
        if (
            can_publish and service and service.get("enabled", True)
            and (service.get("group_chat_id") or service.get("max_chat_id"))
        ):
            year, month = map(int, publication_month.split("-"))
            lines += ["", f"Выберите вид отправки графика на {month_title(year, month)}."]
            formats = schedule_plan.PUBLICATION_FORMATS
            mode = service.get("schedule_publication_format", "text")
            if mode not in formats:
                mode = formats[0]
            rows.append([
                publication_button(
                    ("✅ " if choice == mode else "") + label, choice, service_id,
                    help_arg,
                )
                for choice, label in schedule_send_actions.items() if choice in formats
            ])
        rows.append([InlineKeyboardButton(
            text="У кого нет тг",
            callback_data=f"service:service_sync:{service_id}",
        )])
        rows.append([
            readiness_button("⬅️ Назад", "month", service_id, f"{help_arg}.0" if publication_month else None),
            InlineKeyboardButton(text="❓ Справка", callback_data=f"xls:help:{service_id}:{help_arg}"),
        ])
        await _send_dialog(
            message, "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            _dialog_keep_rows=True, _dialog_add_button_icons=False,
            _dialog_guard=owns_screen,
            parse_mode=None,
        )

    def keyboard_size(markup: InlineKeyboardMarkup) -> int:
        return sum(len(row) for row in markup.inline_keyboard)

    async def send_service_card(
        message: Message, actor_id: int, service: dict, *, refresh_valid=None,
        visible: list[dict] | None = None,
    ) -> bool:
        if visible is None:
            visible = admin_services(service_registry(), actor_id)
        service_id = service["id"]
        service = next((item for item in visible if item["id"] == service_id), None)
        if service is None:
            raise PermissionError(
                "Настройки доступны только администратору этого служения."
            )
        response = f"📋 {service_label(service)} · {service_status(service)}"
        keyboard = service_card_keyboard(service_id, show_list=len(visible) > 1)
        if refresh_valid is not None:
            # Отдельные префиксы позволяют отвергнуть кнопку даже после перезапуска
            # процесса или отказа Telegram удалить устаревшее сообщение.
            prefixes = {"service": "hsvc", "rdy": "hr", "svc_tasks": "ht"}
            for row in keyboard.inline_keyboard:
                for button in row:
                    prefix, rest = button.callback_data.split(":", 1)
                    button.callback_data = f"{prefixes[prefix]}:{rest}"
        sent_ids: list[int] = []
        key = (actor_id, service["id"])
        chat_id = getattr(message.chat, "id", actor_id)
        try:
            sent = await _send_dialog(
                message, response,
                reply_markup=keyboard,
                _dialog_keep_rows=True, _dialog_add_button_icons=False,
                _dialog_keyboard_limit=keyboard_size(keyboard),
                _dialog_default_back="menu:start",
                _dialog_guard=lambda: is_service_admin(actor_id, service_id),
                _dialog_sent_ids=sent_ids,
            )
        except Exception:
            if refresh_valid is not None:
                for part in sent_ids:
                    await clean_previous_menu_by_id(context.bot, chat_id, part, debug)
                raise
            # Недосланные куски удалятся вместе со старой карточкой.
            previous = last_service_cards.get(key)
            if sent_ids and previous is not None and previous[0] == chat_id:
                previous[1].extend(sent_ids)
            elif sent_ids:
                last_service_cards[key] = (chat_id, sent_ids)
            raise
        if sent is None:
            return False
        if refresh_valid is not None and not refresh_valid():
            for part in sent_ids:
                await clean_previous_menu_by_id(context.bot, chat_id, part, debug)
            return False
        # Последняя карточка служения: её заменяет обновлённая после /here
        # в группе.
        last_service_cards[key] = (chat_id, sent_ids)
        if message.chat.type == SERVICE_CARD_CHAT_TYPE and sent_ids:
            refreshed_card_ids.setdefault(actor_id, {})[service["id"]] = sent_ids[-1]
        return True

    def _task_button(
        actor_id: int,
        service_id: str,
        task: str,
        *,
        operation: str,
        task_choices: dict[str, tuple[int, str, str, str | None]],
    ) -> InlineKeyboardButton:
        token = secrets.token_urlsafe(8)
        task_choices[token] = (actor_id, operation, service_id, task)
        return InlineKeyboardButton(
            text=(
                f"{task_emoji(task)} {task}"
                if len(task) <= 44
                else f"{task_emoji(task)} {task[:41]}..."
            ),
            callback_data=f"task:{operation}:{token}",
        )

    def contact_navigation_callback(
        actor_id: int, service_id: str, action: str
    ) -> str:
        token = secrets.token_urlsafe(8)
        pending_contact_navigation[token] = (actor_id, service_id, action)
        return f"contact_nav:{token}"

    def contact_navigation_button(
        actor_id: int, service_id: str, action: str, text: str | None = None,
    ) -> InlineKeyboardButton:
        labels = {
            "tasks": "⬅️ К задачам",
            "services": "⬅️ К служениям",
            "finish": "✅ Завершить привязку",
            "edit": "👥 К списку ответственных",
            "notify": "🔔 Напоминания",
            "card": "⬅️ К карточке служения",
            "overview": "⬅️ К обзору",
        }
        label = text or labels.get(action) or labels[action.partition(":")[0]]
        return InlineKeyboardButton(
            text=label,
            callback_data=contact_navigation_callback(
                actor_id, service_id, action
            ),
        )

    async def send_task_choices_page(
        message: Message,
        actor_id: int,
        service_id: str,
        operation: str,
        page: int = 0,
    ) -> None:
        pending = pending_inputs.get(actor_id)
        if (
            pending is None
            or pending.get("operation") != operation
            or pending.get("service_id") != service_id
        ):
            await _send_dialog(message, "Выбор задач устарел. Запустите команду заново.",
                parse_mode=None,
            )
            return

        tasks = pending.get("schedule_tasks", [])
        if operation == "service_contact":
            tasks = [
                task for task in tasks
                if not task_is_informational(
                    pending.get("schedule_assignments", {}).get(task, [])
                )
            ]
        tasks = sort_tasks_for_display(tasks, service_id)
        page_size = 3
        page_count = max(1, (len(tasks) + page_size - 1) // page_size)
        page = min(max(page, 0), page_count - 1)
        page_tasks = tasks[page * page_size:(page + 1) * page_size]
        registry = service_registry()
        service = (
            service_by_id(registry, service_id) if registry is not None else None
        )
        service_context = (
            service_label(service) if service is not None else service_id.upper()
        )
        rows = []
        if operation == "service_contact":
            rows.extend(
                [
                    _task_button(
                        actor_id,
                        service_id,
                        task,
                        operation=operation,
                        task_choices=pending_task_choices,
                    )
                ]
                for task in page_tasks
            )
            rows.append([
                contact_navigation_button(
                    actor_id,
                    service_id,
                    (
                        f"overview:{pending.get('overview_index', 0)}"
                        if "overview_events" in pending
                        else "services"
                    ),
                )
            ])
        else:
            for task in page_tasks:
                token = secrets.token_urlsafe(8)
                pending_notify_task_choices[token] = (
                    actor_id, service_id, task
                )
                label = task if len(task) <= 48 else task[:45] + "..."
                if task_is_informational(
                    pending.get("schedule_assignments", {}).get(task, [])
                ):
                    label = f"ℹ️ {label} · инфо"
                rows.append([
                    InlineKeyboardButton(
                        text=(
                            label
                            if label.startswith("ℹ️ ")
                            else f"{task_emoji(task)} {label}"
                        ),
                        callback_data=f"notify_task:{token}",
                    )
                ])
            token = secrets.token_urlsafe(8)
            pending_notify_task_choices[token] = (actor_id, service_id, None)
            rows.append([
                InlineKeyboardButton(
                    text="⬅️ К настройкам",
                    callback_data=f"notify_task:{token}",
                )
            ])

        navigation = []
        if page > 0:
            token = secrets.token_urlsafe(8)
            pending_task_pages[token] = (
                actor_id, operation, service_id, page - 1
            )
            navigation.append(
                InlineKeyboardButton(
                    text="⬅️ Назад", callback_data=f"task_page:{token}"
                )
            )
        if page + 1 < page_count:
            token = secrets.token_urlsafe(8)
            pending_task_pages[token] = (
                actor_id, operation, service_id, page + 1
            )
            navigation.append(
                InlineKeyboardButton(
                    text="➡️ Далее", callback_data=f"task_page:{token}"
                )
            )
        if navigation:
            rows.append(navigation)

        if operation == "service_contact":
            prompt = (
                f"🔗 Привязка ответственных · "
                f"{service_context}"
                f"\n📊 Задачи {page * page_size + 1}-"
                f"{min((page + 1) * page_size, len(tasks))} из {len(tasks)}"
                "\nℹ️ Выберите задачу из графика."
                if tasks
                else "🔗 Привязка ответственных\n"
                "⚪ В графике нет задач с ответственными."
            )
        else:
            prompt = (
                "📝 Личный шаблон\n"
                f"📊 Задачи {page * page_size + 1}-"
                f"{min((page + 1) * page_size, len(tasks))} из {len(tasks)}"
                "\nℹ️ Выберите задачу из графика."
                if tasks
                else "📝 Личный шаблон\n"
                "⚪ В графике нет задач с ответственными."
            )
        await _send_dialog(message, prompt,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode=None,
        )

    async def offer_contact_name_choices(
        message: Message,
        actor_id: int,
        service_id: str,
        task: str,
        notice: str | None = None,
    ) -> None:
        pending = pending_inputs.get(actor_id)
        if (
            pending is None
            or pending.get("operation") != "service_contact"
            or pending.get("service_id") != service_id
            or task not in pending.get("schedule_assignments", {})
        ):
            await _send_dialog(message, "Задача отсутствует в актуальном файле расписания.",
                parse_mode=None,
            )
            return

        if task_is_informational(
            pending["schedule_assignments"].get(task, [])
        ):
            debug.debug(
                "Отклонён выбор информационной записи для привязки: %s",
                task,
            )
            await _send_dialog(
                message,
                "Эта запись — не задача, а пометка о дне служения.",
                parse_mode=None,
            )
            return
        pending["step"] = "choose_contact_person"
        pending["active_task"] = task
        pending.pop("contact_mode", None)
        for token, choice in list(pending_contact_person_choices.items()):
            if choice[:3] == (actor_id, service_id, task):
                pending_contact_person_choices.pop(token, None)
        for token, choice in list(pending_contact_navigation.items()):
            if choice[:2] == (actor_id, service_id):
                pending_contact_navigation.pop(token, None)
        registered = pending.get("registered_contacts", {}).get(task, [])
        contacts_by_name = unambiguous_contacts(registered, by_task=False)
        rows = []
        bound_count = 0
        names = task_assignment_names(
            pending["schedule_assignments"][task]
        )
        for person_name in names:
            contact = contacts_by_name.get(person_name)
            if contact:
                bound_count += 1
                status = "✅"
                suffix = (
                    f" · @{contact['username']}"
                    if contact["username"]
                    else " · привязан"
                )
            else:
                status = "⚪"
                suffix = " · не привязан"
            token = secrets.token_urlsafe(8)
            pending_contact_person_choices[token] = (
                actor_id, service_id, task, person_name
            )
            label = f"{status} {person_name}{suffix}"
            if len(label) > 60:
                label = label[:57] + "..."
            rows.append([
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"contact_person:{token}",
                )
            ])
        rows.append([
            contact_navigation_button(actor_id, service_id, "tasks")
        ])
        text = (
            f"👥 Ответственные · {task_emoji(task)} {task}\n"
            f"📊 Привязано {bound_count} из {len(names)} участников\n"
            "ℹ️ Выберите имя для привязки или изменения."
        )
        if notice:
            text = notice + "\n\n" + text
        await _send_dialog(message, text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode=None,
        )

    def contact_members(
        registry, pending: dict, service_id: str
    ) -> list[dict]:
        """Состав служения для привязки: «Списки», привязанные и люди графика.

        Для каждого человека — задачи в графике месяца и статус привязки.
        """
        schedule_tasks: dict[str, list[str]] = {}
        # Убранные из состава в этой сессии не возвращаются из графика.
        removed = set(pending.get("removed_members", ()))
        for task, task_info in pending.get("schedule_assignments", {}).items():
            if task_is_informational(task_info):
                continue
            for name in task_assignment_names(task_info):
                if name not in removed:
                    schedule_tasks.setdefault(name, []).append(task)
        bound = unambiguous_contacts(
            (contact for contacts in pending.get("registered_contacts", {}).values() for contact in contacts),
            by_task=False,
        )
        people: dict[str, dict] = {}
        for member in registry.list_service_members(service_id):
            people[member["name"]] = {
                "name": member["name"],
                "in_list": member["in_list"],
                "telegram_id": member["telegram_id"],
                "username": member["username"],
                "source": member["source"],
            }
        for name in schedule_tasks:
            people.setdefault(
                name,
                {
                    "name": name, "in_list": False,
                    "telegram_id": None, "username": "", "source": "",
                },
            )
        for person in people.values():
            contact = bound.get(person["name"])
            if not person["telegram_id"] and contact:
                person["telegram_id"] = contact["telegram_id"]
                person["username"] = contact.get("username") or ""
            person["schedule_tasks"] = sort_tasks_for_display(
                schedule_tasks.get(person["name"], []), service_id,
            )
        return list(people.values())

    async def send_member_choices(
        message: Message,
        actor_id: int,
        service_id: str,
        page: int = 0,
        notice: str | None = None,
    ) -> None:
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        service = service_by_id(registry, service_id) if registry else None
        if (
            pending is None
            or pending.get("operation") != "service_contact"
            or pending.get("service_id") != service_id
            or service is None
        ):
            await _send_dialog(
                message, "Привязка устарела. Откройте её заново.",
                parse_mode=None,
            )
            return
        people = contact_members(registry, pending, service_id)
        has_roster = any(person["in_list"] for person in people)
        page_count = max(1, (len(people) + MEMBER_PAGE_SIZE - 1) // MEMBER_PAGE_SIZE)
        page = min(max(page, 0), page_count - 1)
        pending.update(
            {
                "step": "choose_member",
                "contact_mode": "person",
                "member_page": page,
                "member_names": [person["name"] for person in people],
                "member_owners": registry.member_card_owners(service_id),
            }
        )
        pending.pop("active_task", None)
        pending.pop("active_contact_name", None)
        for token, choice in list(pending_contact_person_choices.items()):
            if choice[:2] == (actor_id, service_id):
                pending_contact_person_choices.pop(token, None)
        for token, choice in list(pending_contact_navigation.items()):
            if choice[:2] == (actor_id, service_id):
                pending_contact_navigation.pop(token, None)
        rows = []
        for person in people[page * MEMBER_PAGE_SIZE:(page + 1) * MEMBER_PAGE_SIZE]:
            added = person["source"] == "manual" and not person["in_list"]
            if person["telegram_id"]:
                label = f"✅ {'🆕 ' if added else ''}{person['name']}" + (
                    f" · @{person['username']}" if person["username"] else ""
                )
            elif added:
                label = f"⚪ 🆕 {person['name']} · не привязан"
            elif has_roster and not person["in_list"]:
                label = f"⚠️ {person['name']} · нет в списке"
            else:
                label = f"⚪ {person['name']} · не привязан"
            if len(label) > 60:
                label = label[:57] + "..."
            token = secrets.token_urlsafe(8)
            pending_contact_person_choices[token] = (
                actor_id, service_id, None, person["name"]
            )
            rows.append([
                InlineKeyboardButton(
                    text=label, callback_data=f"contact_person:{token}"
                )
            ])
        navigation = [
            InlineKeyboardButton(
                text=text,
                callback_data=contact_navigation_callback(
                    actor_id, service_id, f"members:{target}"
                ),
            )
            for target, text in (
                (page - 1, "⬅️ Назад"), (page + 1, "Далее ➡️"),
            )
            if 0 <= target < page_count
        ]
        if navigation:
            rows.append(navigation)
        rows.append([
            InlineKeyboardButton(
                text="➕ Добавить участника",
                callback_data=contact_navigation_callback(
                    actor_id, service_id, "add_member"
                ),
            )
        ])
        rows.append([
            contact_navigation_button(
                actor_id, service_id, "summary:current", "📊 Свод инф.",
            ),
        ])
        if "overview_events" in pending:
            # «👥 Команда» открывается списком людей; кто служит по
            # датам графика — отдельной кнопкой.
            rows.append([
                contact_navigation_button(
                    actor_id, service_id,
                    f"overview:{pending.get('overview_index', 0)}",
                    "🗓 По датам графика",
                ),
                contact_navigation_button(actor_id, service_id, "card"),
            ])
        else:
            rows.append([
                contact_navigation_button(actor_id, service_id, "services")
            ])
        linked = sum(1 for person in people if person["telegram_id"])
        lines = [
            f"{service_label(service)} › 👥 Состав",
            f"📊 Привязано {linked} из {len(people)}"
            + (f" · стр. {page + 1} из {page_count}" if page_count > 1 else ""),
            "ℹ️ Выберите человека: Telegram, задачи или удаление из "
            "состава. Telegram привязывается сразу ко всем его задачам.",
        ]
        if not people:
            lines[1] = "⚪ В «Списках» и графике пока никого нет."
        if any(
            person["source"] == "manual" and not person["in_list"]
            for person in people
        ):
            lines.append("🆕 — добавлен(а) в боте (например, из опроса), в конце списка.")
        if has_roster and any(
            not person["in_list"] and person["source"] != "manual"
            for person in people
        ):
            lines.append("⚠️ нет в списке — человек есть в графике, но не в «Списках».")
        text = "\n".join(lines)
        if notice:
            text = notice + "\n\n" + text
        await _send_dialog(
            message,
            text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode=None,
            _dialog_keyboard_limit=MEMBER_PAGE_SIZE + 4,
            _dialog_keep_rows=True,
        )

    async def show_member_summary(
        message: Message, actor_id: int, service_id: str, which: str,
    ) -> None:
        registry = service_registry()
        if not is_service_admin(actor_id, service_id):
            raise PermissionError("Недостаточно прав.")
        pending = pending_inputs[actor_id]
        pending["step"] = "member_summary"
        request_token = secrets.token_urlsafe(9)
        pending["member_summary_token"] = request_token
        now = datetime.now(context.timezone)
        year, month = (now.year, now.month) if which == "current" else next_month(
            now.year, now.month,
        )
        service = registry.get_service(service_id)
        people = sorted(
            registry.readiness_people(service_id, include_membership_ids=True),
            key=lambda person: (person["name"].casefold(), person["key"]),
        )
        selected, dates, previous = await asyncio.to_thread(
            schedule_plan.member_month_assignments,
            registry, service_id, date(year, month, 1), people,
        )
        if (
            pending_inputs.get(actor_id) is not pending
            or pending.get("step") != "member_summary"
            or pending.get("member_summary_token") != request_token
        ):
            return
        if not is_service_admin(actor_id, service_id):
            raise PermissionError("Недостаточно прав.")
        bundles = readiness.week_bundles(registry, service_id, people)
        common_limit = service_month_limit(registry, service_id)
        status = (
            "⚪ График месяца не сохранён."
            if selected is None else
            "📝 Предварительный график не утверждён."
            if selected["approved"] is None else
            "✅ Утверждённый график с заменами."
        )
        lines = [
            f"📊 {service_label(service)} · ответственные · {month_title(year, month)}",
            status,
        ]
        if not people:
            lines += ["", "⚪ Участники не добавлены."]
        for person in people:
            key = person["key"]
            short = display_name(person)
            name = person["name"]
            label = f"{name} ({user_link(person.get('telegram_id'), short)})"
            tasks = person["tasks"]
            linked = bundles.get(key, frozenset())
            task_text = " + ".join(task for task in tasks if task in linked)
            unlinked = [task for task in tasks if task not in linked]
            task_text = ", ".join(filter(None, [task_text, *unlinked])) or "нет"
            own_limit = person.get("month_limit")
            limit = own_limit if own_limit is not None else common_limit
            source = "индивидуально" if own_limit is not None else "служение"
            own_day = person.get("day_offset")
            chosen = ", ".join(f"{day:%d.%m}" for day in sorted(dates.get(key, ())))
            last = previous.get(key)
            try:
                partner = registry.member_together(service_id, name)
            except ValueError:
                together = ["🤝 Вместе · Проверьте привязки участников"]
            else:
                together = []
                if partner:
                    peer_service = partner["service_id"]
                    if is_service_admin(actor_id, peer_service):
                        other_service = registry.get_service(peer_service)
                        if other_service and not other_service.get("archived"):
                            together = [f"🤝 Вместе · {partner['name']} — {other_service['name']}"]
                    if not together:
                        together = ["🤝 Вместе · Связь с другим служением"]
            lines += [
                "", label, f"Задачи: {task_text}", *together,
                f"В месяц: {month_limit_label(limit)} ({source}) · "
                + (member_day_label(own_day) if own_day is not None else "день служения"),
                f"Назначения: {chosen or 'нет'}",
                f"Предыдущее служение: {last:%d.%m.%Y}" if last else
                "Предыдущее служение: нет данных",
            ]
        other = "next" if which == "current" else "current"
        rows = [[contact_navigation_button(
            actor_id, service_id, f"summary:{other}",
            "➡️ Следующий месяц" if which == "current" else "⬅️ Текущий месяц",
        )], [contact_navigation_button(
            actor_id, service_id, "members:0", "⬅️ К ответственным",
        )]]
        await _send_dialog(
            message, "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True, _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
            parse_mode=None,
        )

    def refresh_registered_contacts(actor_id: int, service_id: str) -> None:
        """Привязки сессии «Состава» — заново из базы после правки."""
        pending = pending_inputs.get(actor_id)
        if pending is None:
            return
        try:
            contacts = service_registry().list_responsible_contacts(
                actor_id, service_id
            )
        except (PermissionError, ValueError, sqlite3.Error):
            debug.exception("Не удалось обновить список привязок")
            return
        pending["registered_contacts"] = {}
        for contact in contacts:
            pending["registered_contacts"].setdefault(
                contact["task"], []
            ).append(contact)

    def member_card_state(actor_id: int, service_id: str, token: str) -> dict | None:
        """Карточка человека в «Составе» — только из своей сессии привязки."""
        pending = pending_inputs.get(actor_id)
        card = (pending or {}).get("member_card")
        if (
            pending is None
            or pending.get("operation") != "service_contact"
            or pending.get("service_id") != service_id
            or card is None
            or card.get("token") != token
        ):
            return None
        return card

    MEMBER_DAYS = (-6, -5, -4, -3, -2, -1, 0, 1, 2)

    def member_day_label(offset: int) -> str:
        weekday = schedule_plan.WEEKDAYS[(6 + offset) % 7]
        return f"{weekday} (вс {offset:+d})"

    def reminder_anchor_text(reminder: dict) -> str:
        """От какого дня считается срок напоминания (решение 17, 5а)."""
        offset = reminder_day_offset(reminder)
        if offset:
            return f"дня задачи — {member_day_label(offset)}"
        return "воскресенья"

    def upcoming_group_reminder(registry, reminder: dict, now: datetime):
        occurrence = group_reminder_occurrence(
            now, reminder, registry, reminder["service_id"],
        )
        if occurrence is None:
            return None
        event_date, send_date, source_sunday = occurrence
        snapshot = (
            schedule_plan.approved_range_week(
                registry, reminder["service_id"], source_sunday,
            )
            if source_sunday is not None else None
        )
        period_label = None
        if snapshot is not None:
            window = snapshot[0]
            start = source_sunday + timedelta(days=window[0])
            end = source_sunday + timedelta(days=window[1])
            period_label = (
                f"{start:%d.%m} ({schedule_plan.WEEKDAYS[start.weekday()]}) – "
                f"{end:%d.%m} ({schedule_plan.WEEKDAYS[end.weekday()]})"
            )
        return event_date, send_date, source_sunday, period_label

    # Лимит служений в месяц (решение 12): готовые диапазоны и «Вручную» —
    # минимум, затем максимум кнопками.
    LIMIT_PRESETS = ((0, 2), (1, 2), (1, 3))

    def month_limit_label(limit) -> str:
        if limit is None or limit == (0, None):
            return "без лимита"
        low, high = limit
        if high == 0:
            return "0 — не ставить"
        if high == low:
            return f"ровно {low}"
        return f"от {low}" if high is None else f"{low}–{high}"

    def service_month_limit(registry, service_id: str):
        """Лимит служения для всех; None — без лимита."""
        settings = registry.get_readiness_settings(service_id)
        if not settings["month_min"] and settings["month_max"] is None:
            return None
        return (settings["month_min"], settings["month_max"])

    def month_limit_value(value: str):
        """«n» — без лимита, «1_3» — диапазон, «2_x» — от 2."""
        if value == "n":
            return (0, None)
        low, _, high = value.partition("_")
        if not low.isdigit() or not (high == "x" or high.isdigit()):
            raise ValueError("Неизвестный лимит.")
        return (int(low), None if high == "x" else int(high))

    def month_limit_choices(value: str) -> tuple[str, list[tuple[str, str]]]:
        """Шаг выбора лимита: «m» — минимум, «m2» — максимум от 2."""
        if value == "m":
            return "Минимум служений в месяц:", [
                (str(low), f"m{low}") for low in range(0, 6)
            ]
        if value.startswith("m") and value[1:].isdigit():
            low = int(value[1:])
            return f"Минимум {low}. Максимум служений в месяц:", [
                ("0 — не ставить" if high == 0 else str(high), f"{low}_{high}")
                for high in range(low, 6)
            ] + [("без верхней границы", f"{low}_x")]
        return "", [("без лимита", "n")] + [
            (f"{low}–{high}", f"{low}_{high}") for low, high in LIMIT_PRESETS
        ] + [("✏️ Вручную", "m")]

    def member_button(text: str, action: str, service_id: str, token: str,
                      arg: str | None = None) -> InlineKeyboardButton:
        data = f"mbr:{action}:{service_id}:{token}" + (f".{arg}" if arg else "")
        return InlineKeyboardButton(text=text, callback_data=data)

    def member_week_label(
        registry: Any, service_id: str, own: list[str] | None,
        tasks: list[str],
    ) -> str:
        """Задачи человека «в одну неделю»: личные или как у служения."""
        if own is not None:
            if not own:
                return "не связывать"
            working = [task for task in own if task in tasks]
            return " + ".join(own) + (
                " (личное)" if len(working) > 1
                else " (личное, не действует — у человека нет двух из них)"
            )
        linked = [
            task["name"] for task in registry.list_service_tasks(service_id)
            if task["same_week"] and task["name"] in tasks
        ]
        return "как у служения — " + (
            " + ".join(linked) if len(linked) > 1 else "нет"
        )

    async def show_member_week(
        message: Message, actor_id: int, service_id: str,
        notice: str | None = None,
    ) -> None:
        """«🔗 В одну неделю» человека: какие его задачи он берёт вместе."""
        card = pending_inputs[actor_id]["member_card"]
        selected = card["week_sel"]
        token = card["token"]
        lines = [
            f"🔗 В одну неделю · {card['name']}",
            "",
            "Отметьте задачи, которые человек берёт вместе в одну неделю "
            "(звук в вс и спевка в ср) — хотя бы две. «↩️ Как у служения» — "
            "по отметкам «🔗» в задачах служения.",
        ]
        if notice:
            lines = [notice, ""] + lines
        buttons = [
            member_button(
                f"{'☑️' if task in selected else '⬜'} {task}"[:60],
                "wt", service_id, token, str(index),
            )
            for index, task in enumerate(card["tasks"])
        ]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        rows.append([member_button("✅ Сохранить", "ws", service_id, token)])
        rows.append([
            member_button("↩️ Как у служения", "wa", service_id, token),
            member_button("🚫 Не связывать", "wn", service_id, token),
        ])
        rows.append([member_button("⬅️ К человеку", "card", service_id, token)])
        await _send_dialog(
            message, "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            parse_mode=None,
        )

    async def show_member_together(message, actor_id, service_id, *,
                                   selection=None, page=0, notice=None):
        registry = service_registry()
        card = pending_inputs[actor_id]["member_card"]
        token, name = card["token"], card["name"]
        service = service_by_id(registry, service_id)
        path = f"🤝 {service_label(service)} › Состав › {name} › Вместе"
        pair_problem = None
        try:
            peer = registry.member_together(service_id, name)
        except ValueError as exc:
            peer, pair_problem, selection = None, str(exc), None
        rows = []
        lines = [path]
        if notice:
            lines += [notice]
        if selection is not None:
            if selection == "services":
                choices = [(item["id"], service_label(item))
                           for item in registry.list_services()
                           if item["enabled"] and is_service_admin(actor_id, item["id"])]
                lines += ["Выберите служение."]
            else:
                if not is_service_admin(actor_id, selection):
                    raise PermissionError("Нет прав на выбранное служение.")
                card["peer_owners"] = registry.member_card_owners(selection)
                choices = [(item["name"], item["name"])
                           for item in registry.list_service_members(selection)
                           if (selection, item["name"]) != (service_id, name)]
                lines += [f"Выберите участника: {service_label(service_by_id(registry, selection))}."]
            page = max(0, min(page, max(0, (len(choices) - 1) // 5)))
            nonce = secrets.token_hex(2)
            card["pair_choices"] = (nonce, selection, choices)
            card.pop("pair_confirm", None)
            for i in range(page * 5, min(len(choices), page * 5 + 5)):
                rows.append([member_button(choices[i][1], "pairchoose", service_id,
                                           token, f"{nonce}.{i}")])
            nav = []
            if page:
                nav.append(member_button("⬅️ Назад", "pairpage", service_id,
                                         token, f"{nonce}.{page - 1}"))
            if (page + 1) * 5 < len(choices):
                nav.append(member_button("Далее ➡️", "pairpage", service_id,
                                         token, f"{nonce}.{page + 1}"))
            if nav:
                rows.append(nav)
            if not choices:
                lines += ["Нет доступных участников."]
            rows.append([member_button("⬅️ К настройке пары", "pair", service_id, token)])
        else:
            card.pop("pair_choices", None)
            card.pop("pair_confirm", None)
            if peer:
                peer_service = service_by_id(registry, peer["service_id"])
                peer_label = service_label(peer_service) if peer_service else "служение недоступно"
                lines += [f"В один день: {peer['name']} — {peer_label}."]
                rows.append([
                    member_button("Изменить участника", "pairservices", service_id, token),
                    member_button("Удалить связь", "pairdelete", service_id, token),
                ])
            elif pair_problem:
                lines += [pair_problem]
            else:
                lines += ["Совместное служение не настроено.",
                          "Выберите участника своего или другого служения."]
                rows.append([member_button("Выбрать служение", "pairservices", service_id, token)])
            rows.append([member_button("⬅️ К участнику", "card", service_id, token),
                         member_button("? Справка", "pairhelp", service_id, token)])
        await _send_dialog(message, "\n".join(lines),
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                           _dialog_keep_rows=True,
                           _dialog_keyboard_limit=sum(len(row) for row in rows), _dialog_add_button_icons=False, parse_mode=None)

    async def show_member_card(
        message: Message, actor_id: int, service_id: str, name: str,
        notice: str | None = None,
    ) -> None:
        """Человек в составе: Telegram, задачи, удаление."""
        registry = service_registry()
        pending = pending_inputs[actor_id]
        owners = pending.get("member_owners")
        expected = owners.get(name) if owners is not None and not notice else ...
        owner = registry.member_card_owner(service_id, name, expected)
        task_revision = registry.member_task_revision(service_id)
        if owners is not None:
            owners[name] = owner
        service = service_by_id(registry, service_id)
        member = next(
            (item for item in registry.list_service_members(service_id)
             if item["name"] == name),
            None,
        )
        person = next(
            (item for item in registry.readiness_people(service_id)
             if item["name"] == name),
            None,
        )
        # «Списки» (или заданные в боте) и привязки к задачам.
        tasks = sort_tasks_for_display(dict.fromkeys(
            (member or {}).get("tasks", []) + (person or {}).get("tasks", [])
        ), service_id)
        token = secrets.token_urlsafe(6)
        pending["step"] = "member_card"
        pending["member_card"] = {
            "token": token, "name": name, "tasks": tasks, "owner": owner, "task_revision": task_revision,
        }
        telegram_id = (person or member or {}).get("telegram_id")
        # Действующий личный день (у человека может быть несколько строк).
        day_offset = (person or member or {}).get("day_offset")
        username = (person or member or {}).get("username")
        if member is None:
            origin = "⚠️ нет в «Списках» (есть в графике или привязках)"
        elif member["in_list"]:
            origin = "«Списки» Excel"
        elif member["source"] == "manual":
            origin = "добавлен(а) в боте"
        else:
            origin = "⚠️ нет в «Списках»"
        lines = [
            f"👤 {service_label(service)} › Состав › {name}",
            "",
            "Telegram: " + (
                (f"@{username}" if username else f"ID {telegram_id}")
                if telegram_id else "⚪ не привязан"
            ) + (
                f"\n⏳ ждёт @{waiting} — привяжется, когда он(а) напишет боту"
                if (waiting := registry.username_binding(service_id, name))
                else ""
            ),
            f"Источник: {origin}",
            "Короткое имя: " + (
                registry.service_display_names(service_id).get(name) or "не задано"
            ),
            "Задачи: " + (", ".join(tasks) or "⚠️ нет — в график не попадает")
            + (" (заданы в боте)" if member and member["tasks_manual"] else ""),
            "📅 День служения: " + (
                member_day_label(day_offset)
                if day_offset is not None else "как у всех"
            ),
            "🔢 Служений в месяц: " + (
                month_limit_label(personal) + " (личный)"
                if (personal := (member or {}).get("month_limit")) is not None
                else "как у служения — " + month_limit_label(
                    service_month_limit(registry, service_id)
                )
            ),
        ]
        pair_problem = None
        try:
            peer = registry.member_together(service_id, name)
        except ValueError as exc:
            peer, pair_problem = None, str(exc)
        lines.append("🤝 Вместе: " + (pair_problem or (
            f"{peer['name']} — {next((service_label(s) for s in registry.list_services() if s['id'] == peer['service_id']), 'служение недоступно')}"
            if peer else "не настроено"
        )))
        if len(tasks) > 1:
            lines.append("🔗 В одну неделю: " + member_week_label(
                registry, service_id, (member or {}).get("week_tasks"), tasks,
            ))
        scheduled = next(
            (item["schedule_tasks"]
             for item in contact_members(registry, pending, service_id)
             if item["name"] == name),
            [],
        )
        if scheduled:
            lines.append("В графике по датам: " + ", ".join(scheduled))
        if notice:
            lines = [notice, ""] + lines
        rows = [
            [member_button("🔄 Telegram", "bind", service_id, token),
             member_button("✏️ Имя", "short", service_id, token)],
        ]
        actions = []
        if registry.list_service_tasks(service_id):
            actions.append(member_button("📝 Задачи", "tasks", service_id, token))
        if member is not None:
            actions.append(member_button("🤝 Вместе", "pair", service_id, token))
        if actions:
            rows.append(actions)
        if member is not None:
            rows.append([
                member_button("📅 Свой день", "day", service_id, token),
                member_button("🔢 В месяц", "lim", service_id, token),
            ])
            if len(tasks) > 1:
                rows.append([
                    member_button("🔗 В одну неделю", "wk", service_id, token)
                ])
        if member is not None or person is not None:
            # Только в графике — удалять из состава нечего.
            rows.append([
                member_button("🗑 Удалить из состава", "del", service_id, token)
            ])
        rows.append([member_button("⬅️ К составу", "back", service_id, token),
                     member_button("? Справка", "help", service_id, token)])
        await _send_dialog(
            message, "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows), _dialog_add_button_icons=False,
            parse_mode=None,
        )

    async def show_short_name_input(
        message: Message, service_id: str, card: dict, notice: str = "",
    ) -> None:
        await _send_dialog(
            message,
            f"✏️ Короткое имя › {card['name']}\n\n"
            f"Введите имя до {SHORT_NAME_LIMIT} символов, например «Василий» "
            "или «В. П.». Оно будет видно в графиках и напоминаниях. "
            "Полное имя для Excel и привязки не изменится."
            + (f"\n\n{notice}" if notice else ""),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [member_button(
                    "🧹 Убрать короткое имя", "shortreset", service_id, card["token"],
                )],
                [member_button("⬅️ К человеку", "card", service_id, card["token"])],
            ]),
            parse_mode=None, _dialog_text_limit=1000, _dialog_keep_rows=True,
        )

    async def show_member_tasks(
        message: Message, actor_id: int, service_id: str,
        notice: str | None = None,
    ) -> None:
        """Выбор задач человека (⬜/☑️)."""
        card = pending_inputs[actor_id]["member_card"]
        # Включённые задачи и выключенные, которые у человека уже есть
        # (иначе сохранение молча сняло бы их).
        options = card.setdefault("options", [
            task["name"]
            for task in service_registry().list_service_tasks(service_id)
            if task["enabled"] or task["name"] in card["tasks"]
        ])
        selected = card.setdefault("selected", list(card["tasks"]))
        token = card["token"]
        buttons = [
            member_button(
                f"{'☑️' if task in selected else '⬜'} {task}"[:60],
                "tt", service_id, token, str(index),
            )
            for index, task in enumerate(options)
        ]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        rows.append([member_button("✅ Сохранить", "ts", service_id, token)])
        rows.append([member_button("⬅️ К человеку", "card", service_id, token)])
        text = (
            f"📝 Задачи · {card['name']}\n\nОтметьте задачи, на которые человек "
            "ставится в график. Заданные здесь задачи «Списки» Excel больше "
            "не меняют."
        )
        if notice:
            text = f"{notice}\n\n{text}"
        await _send_dialog(
            message, text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            parse_mode=None,
        )

    @admin_router.callback_query(F.data.startswith("mbr:"))
    async def on_member_card(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback)
            return
        parts = callback.data.split(":")
        if len(parts) != 4:
            await _answer_callback(callback, "⚠️ Меню устарело.")
            return
        _, action, service_id, rest = parts
        token, _, arg = rest.partition(".")
        actor_id = callback.from_user.id
        card = member_card_state(actor_id, service_id, token)
        if card is None:
            await answer_quietly(callback, "⚠️ Этот экран уже устарел.")
            return
        registry = service_registry()
        if not is_service_admin(actor_id, service_id):
            await answer_quietly(callback, "❌ Недостаточно прав.")
            return
        name = card["name"]
        owner = card.get("owner", ...)
        message = callback.message
        screen = (nav_state.get(actor_id) or {}).get("screen")
        source = getattr(message, "message_id", None)
        if (isinstance(screen, int) and isinstance(source, int)
                and screen not in screen_parts.get((message.chat.id, source), (source,))):
            await answer_quietly(callback, "⚠️ Этот экран уже устарел.")
            return
        try:
            if action != "back":
                registry.member_card_owner(service_id, name, owner)
            await clean_previous_menu(message, debug)
            if (member_card_state(actor_id, service_id, token) is not card
                    or (nav_state.get(actor_id) or {}).get("screen") != screen):
                await answer_quietly(callback, "⚠️ Этот экран уже устарел.")
                return
            if action in ("pair", "pairservices"):
                await show_member_together(message, actor_id, service_id,
                                           selection="services" if action == "pairservices" else None)
            elif action in ("help", "pairhelp"):
                await _send_dialog(
                    message, f"ℹ️ {service_label(service_by_id(registry, service_id))} › Состав › {name} › Справка\n\n"
                    "«Имя» меняет короткое имя участника. «Telegram» меняет привязку аккаунта. "
                    "«Вместе» связывает назначения двух участников в один день. "
                    "Неответивший следует датам второго. При несовместимых ответах "
                    "пара для графика не подтверждается: показывается уведомление, "
                    "ответ администратора не требуется. «Свой день» и месячный лимит сохраняются.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        member_button("⬅️ К участнику", "card", service_id, token),
                    ]]), parse_mode=None,
                )
            elif action in ("pairchoose", "pairpage"):
                choices = card.get("pair_choices")
                nonce, _, index = (arg or "").partition(".")
                if not choices or choices[0] != nonce or not index.isdigit():
                    raise ValueError("Этот выбор уже устарел. Откройте настройку пары заново.")
                _, selection, values = choices
                if action == "pairpage":
                    await show_member_together(message, actor_id, service_id,
                                               selection=selection, page=int(index))
                elif int(index) >= len(values):
                    raise ValueError("Этот выбор уже устарел.")
                elif selection == "services":
                    await show_member_together(message, actor_id, service_id,
                                               selection=values[int(index)][0])
                else:
                    if not is_service_admin(actor_id, selection):
                        raise PermissionError("Нет прав на выбранное служение.")
                    peer_name = values[int(index)][0]
                    owners = card.get("peer_owners")
                    card["peer_id"] = registry.member_card_owner(
                        selection, peer_name, owners.get(peer_name) if owners is not None else ...,
                    )
                    confirm = secrets.token_hex(2)
                    card["pair_confirm"] = (confirm, selection, peer_name,
                                               registry.member_together(service_id, name))
                    await _send_dialog(
                        message, f"🤝 {service_label(service_by_id(registry, service_id))} › Состав › {name} › Вместе\n"
                        f"Связать назначения в один день?\n\n{name} — {service_label(service_by_id(registry, service_id))}\n"
                        f"{peer_name} — {service_label(service_by_id(registry, selection))}",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                            [member_button("✅ Связать", "pairset", service_id, token, confirm)],
                            [member_button("⬅️ К выбору участника", "pairpage", service_id, token,
                                           f"{nonce}.{int(index) // 5}")],
                        ]), parse_mode=None,
                    )
            elif action == "pairdelete":
                peer = registry.member_together(service_id, name)
                if not peer:
                    raise ValueError("Связь уже удалена.")
                confirm = secrets.token_hex(2)
                card["pair_confirm"] = (confirm, None, None, peer)
                await _send_dialog(
                    message, f"🤝 {service_label(service_by_id(registry, service_id))} › Состав › {name} › Вместе\nУдалить связь? Сохранённые назначения останутся.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [member_button("✅ Удалить связь", "pairset", service_id, token, confirm)],
                        [member_button("⬅️ К настройке пары", "pair", service_id, token)],
                    ]), parse_mode=None,
                )
            elif action == "pairset":
                confirm = card.get("pair_confirm")
                if not confirm or confirm[0] != arg or confirm[3] != registry.member_together(service_id, name):
                    raise ValueError("Настройка изменилась. Откройте пару заново.")
                registry.set_member_together(
                    actor_id, service_id, name, confirm[1], confirm[2], expected_peer=confirm[3],
                    expected_membership=owner, expected_peer_id=card.get("peer_id", ...),
                )
                await show_member_card(message, actor_id, service_id, name, "✅ Настройка пары сохранена.")
            elif action == "card":
                await show_member_card(message, actor_id, service_id, name)
            elif action == "back":
                pending_inputs[actor_id].pop("member_card", None)
                await send_member_choices(
                    message, actor_id, service_id,
                    pending_inputs[actor_id].get("member_page", 0),
                )
            elif action == "bind":
                pending_inputs[actor_id].pop("member_card", None)
                await offer_contact_user_selection(
                    message, actor_id, service_id, None, name
                )
            elif action == "short":
                pending_inputs[actor_id]["step"] = "member_short_name"
                await show_short_name_input(message, service_id, card)
            elif action == "shortreset":
                registry.set_service_member_short_name(actor_id, service_id, name, "", expected_membership=owner)
                await show_member_card(
                    message, actor_id, service_id, name, "✅ Короткое имя убрано",
                )
            elif action == "tasks":
                card.pop("selected", None)
                card.pop("options", None)
                await show_member_tasks(message, actor_id, service_id)
            elif action == "tt" and arg.isdigit() and "options" in card:
                index = int(arg)
                if index < len(card["options"]):
                    task = card["options"][index]
                    selected = card["selected"]
                    if task in selected:
                        selected.remove(task)
                    else:
                        selected.append(task)
                await show_member_tasks(message, actor_id, service_id)
            elif action == "ts" and "selected" in card:
                try:
                    tasks = registry.set_service_member_tasks(
                        actor_id, service_id, name,
                        [task for task in card["options"] if task in card["selected"]],
                        expected_membership=owner, expected_tasks=card["task_revision"],
                    )
                except ValueError as exc:
                    await show_member_tasks(
                        message, actor_id, service_id,
                        _status_text(str(exc), "⚠️"),
                    )
                else:
                    refresh_registered_contacts(actor_id, service_id)
                    removed = pending_inputs[actor_id].get("removed_members", [])
                    if name in removed:
                        removed.remove(name)
                    await show_member_card(
                        message, actor_id, service_id, name,
                        (
                            "✅ Задачи сохранены: " + ", ".join(tasks)
                            if tasks else
                            "✅ Задачи сняты: в составе остаётся, в график не "
                            "попадает (из составленных графиков убран)"
                        ),
                    )
            elif action == "wk":
                member = next(
                    (item for item in registry.list_service_members(service_id)
                     if item["name"] == name),
                    None,
                )
                own = (member or {}).get("week_tasks")
                card["week_sel"] = [
                    task for task in card["tasks"]
                    if task in (own if own is not None else [
                        item["name"]
                        for item in registry.list_service_tasks(service_id)
                        if item["same_week"]
                    ])
                ]
                await show_member_week(message, actor_id, service_id)
            elif action == "wt" and arg.isdigit() and "week_sel" in card:
                index = int(arg)
                if index < len(card["tasks"]):
                    task = card["tasks"][index]
                    selected = card["week_sel"]
                    if task in selected:
                        selected.remove(task)
                    else:
                        selected.append(task)
                await show_member_week(message, actor_id, service_id)
            elif action in {"ws", "wa", "wn"} and "week_sel" in card:
                chosen = {
                    "ws": [t for t in card["tasks"] if t in card["week_sel"]],
                    "wa": None,
                    "wn": [],
                }[action]
                try:
                    registry.set_service_member_week_tasks(
                        actor_id, service_id, name, chosen, expected_membership=owner,
                        expected_tasks=card["task_revision"],
                    )
                except ValueError as exc:
                    await show_member_week(
                        message, actor_id, service_id,
                        _status_text(str(exc), "⚠️"),
                    )
                else:
                    card.pop("week_sel", None)
                    await show_member_card(
                        message, actor_id, service_id, name,
                        "✅ В одну неделю: " + member_week_label(
                            registry, service_id, chosen, card["tasks"],
                        ),
                    )
            elif action == "day":
                buttons = [
                    member_button(
                        f"📅 {member_day_label(offset)}", "dset", service_id,
                        token, str(offset),
                    )
                    for offset in MEMBER_DAYS
                ]
                rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
                rows.append([member_button(
                    "↩️ Как у всех", "dset", service_id, token, "n"
                )])
                rows.append([member_button(
                    "⬅️ К человеку", "card", service_id, token
                )])
                await _send_dialog(
                    message,
                    f"📅 День служения · {name}\n\nВ какой день человек "
                    "выполняет служение относительно воскресенья графика? "
                    "Например, чт — «вс −3». Показывается в графике и "
                    "публикации.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                    _dialog_keep_rows=True,
                    _dialog_keyboard_limit=sum(len(row) for row in rows),
                    parse_mode=None,
                )
            elif action == "lim" or (
                action == "lset" and arg and arg.startswith("m")
            ):
                title, options = month_limit_choices(arg or "")
                buttons = [
                    member_button(
                        label if label.startswith("✏️") else f"🔢 {label}",
                        "lset", service_id, token, value,
                    )
                    for label, value in options
                ]
                if not title:
                    buttons.insert(0, member_button(
                        "↩️ Как у служения", "lset", service_id, token, "s"
                    ))
                rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
                rows.append([member_button(
                    "⬅️ К человеку", "card", service_id, token
                )])
                await _send_dialog(
                    message,
                    f"🔢 Служений в месяц · {name}\n\n" + (
                        title or
                        "Сколько раз в месяц человека можно ставить в "
                        "график. Максимум — желательный, при необходимости "
                        "может быть превышен; минимум — бот старается дать "
                        "не меньше. Личный "
                        "лимит главнее лимита служения."
                    ),
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                    _dialog_keep_rows=True,
                    _dialog_keyboard_limit=sum(len(row) for row in rows),
                    parse_mode=None,
                )
            elif action == "lset" and arg:
                limit = None if arg == "s" else month_limit_value(arg)
                registry.set_service_member_limit(
                    actor_id, service_id, name, limit, expected_membership=owner
                )
                await show_member_card(
                    message, actor_id, service_id, name,
                    "✅ Служений в месяц: " + (
                        "как у служения" if limit is None
                        else month_limit_label(limit)
                    ),
                )
            elif action == "dset" and (
                arg == "n" or arg.lstrip("-").isdigit()
            ):
                offset = None if arg == "n" else int(arg)
                registry.set_service_member_day(
                    actor_id, service_id, name, offset, membership_id=None if owner is ... else owner
                )
                await show_member_card(
                    message, actor_id, service_id, name,
                    "✅ День служения: " + (
                        member_day_label(offset) if offset is not None
                        else "как у всех"
                    ),
                )
            elif action == "del":
                await _send_dialog(
                    message,
                    f"🗑 Убрать «{name}» из состава служения?\n\nПривязки к "
                    "задачам удалятся, в распределение графика человек больше "
                    "не попадёт.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [member_button("✅ Да, убрать", "delok", service_id, token)],
                        [member_button("⬅️ К человеку", "card", service_id, token)],
                    ]),
                    _dialog_keep_rows=True,
                    parse_mode=None,
                )
            elif action == "delok":
                in_list = registry.remove_service_member(
                    actor_id, service_id, name, expected_membership=owner
                )
                refresh_registered_contacts(actor_id, service_id)
                pending_inputs[actor_id].pop("member_card", None)
                pending_inputs[actor_id].setdefault(
                    "removed_members", []
                ).append(name)
                notice = f"🗑 «{name}» убран(а) из состава"
                if in_list:
                    notice += (
                        "\nВ «Списках» Excel он(а) остаётся, но бот его "
                        "больше не вернёт — пока не добавите в боте снова."
                    )
                await send_member_choices(
                    message, actor_id, service_id,
                    pending_inputs[actor_id].get("member_page", 0), notice,
                )
            else:
                await show_member_card(
                    message, actor_id, service_id, name, "⚠️ Экран устарел"
                )
            await _answer_callback(callback)
        except (PermissionError, ValueError) as exc:
            await show_member_card(
                message, actor_id, service_id, name, _status_text(str(exc), "⚠️")
            )
            await answer_quietly(callback, _status_text(str(exc), "⚠️"))
        except Exception:  # noqa: BLE001
            debug.exception("Ошибка карточки участника")
            await answer_quietly(callback, "❌ Не удалось выполнить действие.")

    async def return_to_contact_choices(
        message: Message, actor_id: int, notice: str
    ) -> None:
        """Шаг назад из выбора Telegram-пользователя или ввода имени."""
        pending = pending_inputs.get(actor_id)
        if pending is None or pending.get("operation") != "service_contact":
            return
        for request_id, share in list(pending_shares.items()):
            if share[0] == actor_id:
                pending_shares.pop(request_id, None)
        for key in list(pending_admin_confirmations):
            if key[0] == actor_id:
                pending_admin_confirmations.pop(key, None)
        pending.pop("active_contact_name", None)
        await _send_dialog(
            message, notice, parse_mode=None,
            reply_markup=ReplyKeyboardRemove(),
        )
        service_id = pending["service_id"]
        if pending.get("contact_mode") == "person":
            await send_member_choices(
                message, actor_id, service_id, pending.get("member_page", 0)
            )
        elif pending.get("active_task"):
            await offer_contact_name_choices(
                message, actor_id, service_id, pending["active_task"]
            )

    async def offer_contact_task_choices(
        message: Message,
        actor_id: int,
        service_id: str,
    ) -> bool:
        if not await load_contact_context(message, actor_id, service_id):
            return False
        await send_task_choices_page(
            message, actor_id, service_id, "service_contact"
        )
        return True

    async def load_contact_context(
        message: Message,
        actor_id: int,
        service_id: str,
        *,
        force_reload: bool = False,
    ) -> bool:
        registry = service_registry()
        if registry is None:
            await _send_dialog(message, "Реестр настроек служений недоступен.", parse_mode=None
            )
            return False
        task_loader = getattr(context, "load_service_task_assignments", None)
        if not callable(task_loader):
            await _send_dialog(message, "Загрузка задач из файла расписания недоступна.",
                parse_mode=None,
            )
            return False
        current_pending = pending_inputs.get(actor_id)
        if (
            current_pending is None
            or current_pending.get("operation") != "service_contact"
            or current_pending.get("service_id") != service_id
        ):
            await _send_dialog(message, "Сценарий выбора служения отменён или устарел.",
                parse_mode=None,
            )
            return False
        session_id = current_pending.get("session_id")
        try:
            assignments = await (
                task_loader(service_id, force=True) if force_reload
                else task_loader(service_id)
            )
        except (PermissionError, ValueError) as exc:
            await _send_dialog(message, _status_text(str(exc), "❌"), parse_mode=None)
            return False
        except Exception:
            debug.exception("Не удалось прочитать задачи из графика служений")
            await _send_dialog(message, "Не удалось прочитать график служений. "
                "Попробуйте снова; если ошибка повторяется, обратитесь к суперадминистратору.",
                parse_mode=None,
            )
            return False
        try:
            contacts = registry.list_responsible_contacts(actor_id, service_id)
        except (PermissionError, ValueError) as exc:
            await _send_dialog(message, _status_text(str(exc), "❌"), parse_mode=None)
            return False
        except sqlite3.Error:
            debug.exception("Не удалось прочитать привязки ответственных")
            await _send_dialog(message, "Не удалось прочитать список привязанных пользователей.",
                parse_mode=None,
            )
            return False
        pending = pending_inputs.get(actor_id)
        if (
            pending is None
            or pending.get("operation") != "service_contact"
            or pending.get("service_id") != service_id
            or pending.get("session_id") != session_id
        ):
            await _send_dialog(message, "Сценарий выбора служения был отменён во время загрузки графика.",
                parse_mode=None,
            )
            return False
        pending["schedule_assignments"] = assignments
        pending["schedule_tasks"] = sorted(
            task
            for task, task_info in assignments.items()
            if not task_is_informational(task_info)
        )
        informational_tasks = sorted(
            task
            for task, task_info in assignments.items()
            if task_is_informational(task_info)
        )
        if informational_tasks:
            debug.debug(
                "Информационные записи исключены из привязок для %s: %s",
                service_id,
                informational_tasks,
            )
        pending["registered_contacts"] = {}
        for contact in contacts:
            pending["registered_contacts"].setdefault(
                contact["task"], []
            ).append(contact)
        return True

    async def offer_contact_overview(
        message: Message, actor_id: int, service_id: str,
        force_reload: bool = False, members_first: bool = False,
    ) -> None:
        """Show who serves on each upcoming date and whether Telegram is linked."""
        loader = getattr(context, "load_upcoming_service_events", None)
        if loader is None:
            await offer_contact_task_choices(message, actor_id, service_id)
            return
        if not await load_contact_context(
            message, actor_id, service_id, force_reload=force_reload
        ):
            return
        pending = pending_inputs[actor_id]
        try:
            events = await (loader(force=True) if force_reload else loader())
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            debug.exception("Не удалось загрузить график для обзора ответственных")
            events = None
        if pending_inputs.get(actor_id) is not pending:
            return
        # Задача со своим днём (спевка — в файле отдельной средой) — в блоке
        # своего воскресенья.
        own_days = {
            task["name"]: task["day_offset"]
            for task in service_registry().list_service_tasks(service_id)
            if task["day_offset"] is not None
        }
        pending["overview_events"] = (
            None
            if events is None
            else [
                SimpleNamespace(
                    event_date=block["date"],
                    assignments=tuple(block["assignments"]),
                    days=block["days"],
                )
                for block in schedule_plan.week_events(
                    [event for event in events if event.service_id == service_id],
                    own_days,
                )
            ]
        )
        if members_first:
            pending["overview_index"] = 0
            await send_member_choices(message, actor_id, service_id)
            return
        await send_contact_overview(message, actor_id, service_id, 0)

    def contact_overview_text(
        service: dict, events: list | None, index: int, contacts: list[dict]
    ) -> str:
        title = f"👥 Ответственные · {service_label(service)}"
        if events is None:
            return (
                f"{title}\n⚠️ Не удалось загрузить график по датам. "
                "Привязки можно изменить по задачам."
            )
        if not events:
            return (
                f"{title}\n⚪ В ближайшие {UPCOMING_WEEKS} недель событий "
                "этого служения в графике нет."
            )
        event = events[index]
        by_person = unambiguous_contacts(contacts)
        lines = [
            title,
            f"🗓 {event.event_date:%d.%m.%Y}, "
            f"{_WEEKDAYS[event.event_date.weekday()]} · "
            f"{index + 1} из {len(events)}",
        ]
        names_by_task: dict[str, list[str]] = {}
        notes = []
        for assignment in event.assignments:
            if assignment.is_informational:
                notes.append(
                    informational_label(assignment.task, [assignment.name])
                )
                continue
            names = names_by_task.setdefault(assignment.task, [])
            if assignment.name and assignment.name not in names:
                names.append(assignment.name)
        linked = total = 0
        days = getattr(event, "days", {})
        for task, names in sort_tasks_for_display(
            names_by_task.items(), service["id"], name=lambda item: item[0],
        ):
            moment = days.get(task)
            lines.extend(["", f"{task_emoji(task)} {task}" + (
                f" · {_WEEKDAYS[moment.weekday()]} {moment:%d.%m}"
                if moment else ""
            )])
            if not names:
                lines.append("• ⚪ ответственный не указан")
            for name in names:
                total += 1
                contact = by_person.get((task, name))
                if contact is None or not contact.get("telegram_id"):
                    lines.append(f"• {name} — ⚪ не привязан")
                    continue
                linked += 1
                account = (
                    f"@{contact['username']}"
                    if contact.get("username")
                    else "привязан"
                )
                lines.append(f"• {name} — ✅ {account}")
        if notes:
            lines.extend(["", *(f"ℹ️ {note}" for note in notes)])
        lines.extend(["", f"📊 Привязано {linked} из {total}"])
        return "\n".join(lines)

    async def send_contact_overview(
        message: Message, actor_id: int, service_id: str, index: int
    ) -> None:
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        service = service_by_id(registry, service_id) if registry else None
        if pending is None or service is None:
            await _send_dialog(
                message, "Обзор ответственных устарел. Откройте его заново.",
                parse_mode=None,
            )
            return
        events = pending.get("overview_events")
        index = min(max(index, 0), max(len(events or []) - 1, 0))
        pending["overview_index"] = index
        pending["step"] = "overview"
        pending.pop("active_task", None)
        pending.pop("active_contact_name", None)
        for token, choice in list(pending_contact_navigation.items()):
            if choice[:2] == (actor_id, service_id):
                pending_contact_navigation.pop(token, None)
        text = contact_overview_text(
            service,
            events,
            index,
            registry.list_responsible_contacts(actor_id, service_id),
        )
        rows = []
        dates = []
        if events and index > 0:
            dates.append(
                InlineKeyboardButton(
                    text=f"⬅️ {events[index - 1].event_date:%d.%m}",
                    callback_data=contact_navigation_callback(
                        actor_id, service_id, f"overview:{index - 1}"
                    ),
                )
            )
        if events and index + 1 < len(events):
            dates.append(
                InlineKeyboardButton(
                    text=f"➡️ {events[index + 1].event_date:%d.%m}",
                    callback_data=contact_navigation_callback(
                        actor_id, service_id, f"overview:{index + 1}"
                    ),
                )
            )
        if dates:
            rows.append(dates)
        rows.append([contact_navigation_button(actor_id, service_id, "edit")])
        if is_service_admin(actor_id, service_id):
            rows.append(
                [contact_navigation_button(actor_id, service_id, "notify")]
            )
        rows.append([contact_navigation_button(actor_id, service_id, "card")])
        await _send_dialog(
            message,
            text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode=None,
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
        )

    async def offer_notify_task_choices(
        message: Message, actor_id: int, service_id: str
    ) -> bool:
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        if (
            pending is None
            or pending.get("operation") != "service_notify"
            or registry is None
        ):
            await _send_dialog(message, "Пошаговая настройка уведомлений завершена или недоступна.",
                parse_mode=None,
            )
            return False
        if "schedule_assignments" in pending:
            assignments = pending["schedule_assignments"]
        else:
            task_loader = getattr(context, "load_service_task_assignments", None)
            if not callable(task_loader):
                await _send_dialog(message, "Загрузка задач из файла расписания недоступна.",
                    parse_mode=None,
                )
                return False
            try:
                assignments = await task_loader(service_id)
            except Exception:
                debug.exception("Не удалось прочитать задачи из графика служений")
                await _send_dialog(message, "Не удалось прочитать файл графика служений. "
                    "Проверьте доступность расписания и попробуйте снова.",
                    parse_mode=None,
                )
                return False
        pending["schedule_assignments"] = assignments
        pending["schedule_tasks"] = sorted(assignments)
        pending["step"] = "choose_notify_task"
        await send_task_choices_page(
            message, actor_id, service_id, "service_notify"
        )
        return True

    def notification_reminders(
        registry: ServiceRegistry, pending: dict,
    ) -> list[dict]:
        reminders = registry.list_group_reminders(pending["service_id"])
        if pending.get("notify_scoped"):
            return [
                item for item in reminders
                if item.get("task") == pending.get("notify_task")
            ]
        return reminders

    async def show_notification_settings_menu(
        message: Message, actor_id: int, service_id: str
    ) -> None:
        pending = pending_inputs.get(actor_id)
        if (
            pending is None
            or pending.get("operation") != "service_notify"
            or pending.get("service_id") != service_id
        ):
            await _send_dialog(message, "Настройка устарела. Запустите /service_notify заново.",
                parse_mode=None,
            )
            return
        service = service_by_id(service_registry(), service_id)
        if service is None:
            await _send_dialog(message, "Служение не найдено.", parse_mode=None)
            return
        pending["step"] = "menu"
        reminders = notification_reminders(service_registry(), pending)
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=(
                            f"⏰ Напоминания "
                            f"({len(reminders)})"
                        ),
                        callback_data=(
                            f"group_reminder:list:{service_id}:"
                            f"{pending['session_id']}"
                        ),
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="📝 Шаблон по умолчанию",
                        callback_data=(
                            f"group_reminder:default:{service_id}:"
                            f"{pending['session_id']}"
                        ),
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=(
                            "📝 Личные шаблоны "
                            f"({len(pending['personal_templates'])})"
                        ),
                        callback_data=(
                            f"notify_edit:personal:{service_id}:"
                            f"{pending['session_id']}"
                        ),
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="📋 Отчёт админам",
                        callback_data=(
                            f"group_reminder:report:{service_id}:"
                            f"{pending['session_id']}"
                        ),
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="✅ Завершить и сохранить",
                        callback_data=(
                            f"notify_finish:{service_id}:"
                            f"{pending['session_id']}"
                        ),
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="✖️ Закрыть настройку",
                        callback_data=(
                            f"notify_cancel:{service_id}:"
                            f"{pending['session_id']}"
                        ),
                    )
                ],
            ]
        )
        scope = (
            f" · {pending.get('notify_task') or 'Всё служение'}"
            if pending.get("notify_scoped") else ""
        )
        await _send_dialog(message, f"🔔 {service_label(service)}{scope}\n"
            "ℹ️ Выберите, что изменить. Текущие значения сохраняются, "
            "пока вы их не измените.\n"
            "Шаблон по умолчанию и отчёт админам — общие для служения.",
            reply_markup=keyboard,
            parse_mode=None,
        )

    async def show_reminder_rules_menu(
        message: Message, actor_id: int, service_id: str,
        page: int | None = None,
    ) -> None:
        pending = pending_inputs.get(actor_id)
        if (
            pending is None
            or pending.get("operation") != "service_notify"
            or pending.get("service_id") != service_id
        ):
            await _send_dialog(message, "Настройка устарела. Запустите /service_notify заново.",
                parse_mode=None,
            )
            return
        pending["step"] = "reminder_menu"
        registry = service_registry()
        if registry is None:
            await _send_dialog(
                message, "Реестр настроек служений недоступен.",
                parse_mode=None,
            )
            return
        service = service_by_id(registry, service_id)
        if service is None:
            await _send_dialog(message, "Служение не найдено.", parse_mode=None)
            return
        reminders = notification_reminders(registry, pending)
        page_size = 6
        pages = max(1, (len(reminders) + page_size - 1) // page_size)
        page = max(0, min(
            pending.get("reminder_page", 0) if page is None else page, pages - 1
        ))
        pending["reminder_page"] = page
        pending["reminder_menu_ids"] = [
            item["id"] for item in
            reminders[page * page_size:(page + 1) * page_size]
        ]
        scope = (
            f" · {pending.get('notify_task') or 'Всё служение'}"
            if pending.get("notify_scoped") else ""
        )
        default_ttl = service.get("group_reminder_ttl_hours")
        default_ttl_text = (
            "не удалять автоматически" if default_ttl is None
            else f"удалять через {default_ttl} ч"
        )
        lines = [
            f"⏰ {service_label(service)}{scope} · напоминания",
            f"🗑 Срок по умолчанию: {default_ttl_text}",
            "",
        ]
        if pending.get("notify_no_tasks"):
            lines += [
                "ℹ️ У служения нет отдельных задач — показаны общие "
                "напоминания.",
                "",
            ]
        if not reminders:
            lines += [
                "⚪ Напоминаний нет.",
                "Добавьте первое напоминание, чтобы настроить отправку.",
            ]
        elif pages > 1:
            lines.append(f"📊 Страница {page + 1}/{pages}")
        buttons = []
        today = datetime.now(context.timezone).date()
        for index, reminder in enumerate(
            reminders[page * page_size:(page + 1) * page_size],
            start=page * page_size + 1,
        ):
            period_mark = {"pending": "⏳ ", "ended": "⏸ "}.get(
                group_reminder_period_status(registry, reminder, today), ""
            )
            weekday = _WEEKDAYS[
                (6 + reminder_day_offset(reminder) - reminder["reminder_days"]) % 7
            ]
            body = " ".join(
                plain_text(
                    registry.resolve_group_text(reminder, service)
                ).strip().split("\n", 1)[0].split()
            )
            preview = body[:64] + ("…" if len(body) > 64 else "")
            task = (
                f" · {reminder.get('task') or 'Всё служение'}"
                if not pending.get("notify_scoped") else ""
            )
            lines.append(
                f"{index}. {'✅' if reminder['enabled'] else '⏸'} "
                f"{weekday} · {reminder['reminder_time']}{task} · "
                f"{period_mark}{preview}"
            )
            buttons.append(
                InlineKeyboardButton(
                    text=str(index),
                    callback_data=(
                        f"group_reminder:open:{service_id}:"
                        f"{reminder['id']}:{pending['session_id']}"
                    ),
                ),
            )
        if reminders:
            lines += ["", "Выберите номер напоминания, чтобы изменить его."]
        rows = [buttons[index:index + 3] for index in range(0, len(buttons), 3)]
        navigation = []
        for target, label in ((page - 1, "⬅️ Предыдущая"), (page + 1, "➡️ Далее")):
            if 0 <= target < pages:
                navigation.append(InlineKeyboardButton(
                    text=label,
                    callback_data=(
                        f"group_reminder:page:{service_id}:{target}:"
                        f"{pending['session_id']}"
                    ),
                ))
        if navigation:
            rows.append(navigation)
        rows.extend(
            [
                [
                    InlineKeyboardButton(
                        text="📊 Сводка личных",
                        callback_data=(
                            f"group_reminder:summary:{service_id}:"
                            f"{pending['session_id']}"
                        ),
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="🗑 Срок по умолчанию",
                        callback_data=(
                            f"group_reminder:ttl_default:{service_id}:"
                            f"{pending['session_id']}"
                        ),
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="➕ Добавить напоминание",
                        callback_data=(
                            f"group_reminder:add:{service_id}:"
                            f"{pending['session_id']}"
                        ),
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="⬅️ К настройкам",
                        callback_data=(
                            f"group_reminder:root_back:{service_id}:"
                            f"{pending['session_id']}"
                        ),
                    )
                ],
            ]
        )
        await _send_dialog(message, "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode=None,
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            _dialog_text_limit=4000,
        )

    async def show_group_reminder_ttl_default(
        message: Message, actor_id: int, service_id: str
    ) -> None:
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        service = registry.get_service(service_id) if registry else None
        if (
            pending is None
            or pending.get("operation") != "service_notify"
            or pending.get("service_id") != service_id
            or registry is None
            or service is None
        ):
            await _send_dialog(message, "Настройка устарела.", parse_mode=None)
            return
        pending["step"] = "group_reminder_ttl_default"
        current = service.get("group_reminder_ttl_hours")
        status = (
            "не удалять автоматически" if current is None
            else f"удалять через {current} ч"
        )
        values = (
            (0, "🚫 Не удалять"),
            (1, "⏳ 1 ч"),
            (6, "⏳ 6 ч"),
            (24, "⏳ 24 ч"),
            (47, "⏳ 47 ч"),
        )
        buttons = [
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=(
                        f"group_reminder:ttl_default_pick:{service_id}:"
                        f"{value}:{pending['session_id']}"
                    ),
                )
                for value, label in values[index:index + 2]
            ]
            for index in range(0, len(values), 2)
        ]
        buttons.append([InlineKeyboardButton(
            text="⬅️ К напоминаниям",
            callback_data=(
                f"group_reminder:ttl_default_back:{service_id}:"
                f"{pending['session_id']}"
            ),
        )])
        await _send_dialog(
            message,
            f"🗑 Срок жизни групповых напоминаний · {service_label(service)}\n\n"
            f"Сейчас: {status}.\n"
            "Это значение действует для новых отправок, если у напоминания "
            "не задан свой срок. Старые сообщения не удаляются.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
            parse_mode=None,
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=6,
        )

    async def show_group_reminder_ttl(
        message: Message, actor_id: int, service_id: str, reminder_id: int
    ) -> None:
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        if (
            pending is None
            or pending.get("operation") != "service_notify"
            or pending.get("service_id") != service_id
            or registry is None
        ):
            await _send_dialog(message, "Настройка устарела.", parse_mode=None)
            return
        reminder = registry.get_group_reminder(reminder_id)
        service = registry.get_service(service_id)
        if reminder is None or reminder["service_id"] != service_id:
            await _send_dialog(
                message, "Групповое напоминание больше не существует.",
                parse_mode=None,
            )
            return
        if service is None:
            await _send_dialog(message, "Служение не найдено.", parse_mode=None)
            return
        pending["step"] = "group_reminder_ttl"
        pending["ttl_reminder_id"] = reminder_id
        values = (
            (0, "🏠 Как у служения"),
            (1, "⏳ 1 ч"),
            (6, "⏳ 6 ч"),
            (24, "⏳ 24 ч"),
            (47, "⏳ 47 ч"),
        )
        buttons = [
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=(
                        f"group_reminder:ttl_pick:{service_id}:{reminder_id}:"
                        f"{value}:"
                        f"{pending['session_id']}"
                    ),
                )
            ]
            for value, label in values
        ]
        buttons.append([InlineKeyboardButton(
            text="⬅️ К напоминанию",
            callback_data=(
                f"group_reminder:ttl_back:{service_id}:{reminder_id}:"
                f"{pending['session_id']}"
            ),
        )])
        current = (
            "по умолчанию служения" if reminder.get("ttl_hours") is None
            else f"{reminder['ttl_hours']} ч"
        )
        await _send_dialog(
            message,
            f"🗑 Срок жизни · {service_label(service)}\n\n"
            f"Для этого напоминания: {current}.\n"
            "Выберите срок. Если задан срок служения, он будет применён "
            "при выборе «Как у служения».",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
            parse_mode=None,
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=6,
        )

    async def enter_group_reminder_card(
        message: Message,
        actor_id: int,
        service_id: str,
        reminder_id: int,
    ) -> None:
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        if (
            pending is None
            or pending.get("operation") != "service_notify"
            or pending.get("service_id") != service_id
            or registry is None
        ):
            await _send_dialog(message, "Настройка устарела.", parse_mode=None)
            return
        reminder = registry.get_group_reminder(reminder_id)
        service = registry.get_service(service_id)
        if reminder is None or reminder["service_id"] != service_id:
            await _send_dialog(
                message, "Групповое напоминание больше не существует.",
                parse_mode=None,
            )
            return
        if service is None:
            await _send_dialog(message, "Служение не найдено.", parse_mode=None)
            return
        pending.pop("preview_request_id", None)
        pending.pop("ttl_reminder_id", None)
        # A preview can return to the same card. Invalidate callbacks only
        # when moving to another reminder, or presenting a new task picker.
        if pending.get("reminder_id") not in (None, reminder_id):
            pending["session_id"] = secrets.token_urlsafe(9)
        pending["step"] = "group_reminder_card"
        pending["reminder_id"] = reminder_id
        now = datetime.now(context.timezone)
        occurrence_error = None
        try:
            occurrence = upcoming_group_reminder(registry, reminder, now)
        except ValueError as exc:
            occurrence = None
            occurrence_error = str(exc)
        send_text = (
            f"⚠️ Не удалось определить: {occurrence_error}"
            if occurrence_error else
            f"{occurrence[1]:%d.%m.%Y} в {reminder['reminder_time']}"
            if occurrence else "— (период завершён)"
        )
        range_mode = bool(occurrence and occurrence[3])
        body_status = (
            "собственный" if reminder["body"] else
            "используется шаблон по умолчанию"
        )
        current_text = reminder["body"] or registry.resolve_group_text(
            reminder, service
        )
        task_status = (
            f"«{reminder['task']}»" if reminder.get("task")
            else "всего задач 1" if range_mode else "все задачи"
        )
        anchor = (
            "начала периода" if range_mode else reminder_anchor_text(reminder)
        )
        text = (
            f"📝 Напоминание · {service_label(service)}\n\n"
            f"📌 Задача: {task_status}\n"
            f"📅 Срок: за {reminder['reminder_days']} дн. до "
            f"{anchor}\n"
            f"🗓 Период: {period_text(reminder, now.date(), registry)}\n"
            f"✉️ Отправка: {send_text}\n"
            + (
                "Проверьте указанные утверждённые графики или измените "
                "период напоминания.\n"
                if occurrence_error else ""
            )
            + (f"📆 Период работы: {occurrence[3]}\n" if range_mode else "")
            + f"🗑 Удаление в чате: {group_reminder_ttl_text(reminder, service)}\n"
            f"📝 Текст: {body_status}\n"
            f"🔔 Статус: {'включено' if reminder['enabled'] else 'выключено'}"
            f"\n\nТекущий текст напоминания:\n{current_text}"
        )
        buttons = [
            [
                InlineKeyboardButton(
                    text="👁 Предпросмотр",
                    callback_data=(
                        f"group_reminder:preview:{service_id}:{reminder_id}:"
                        f"{pending['session_id']}"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📤 Отправить сейчас",
                    callback_data=(
                        f"group_reminder:send_now:{service_id}:{reminder_id}:"
                        f"{pending['session_id']}"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✏️ Текст",
                    callback_data=(
                        f"group_reminder:edit_text:{service_id}:"
                        f"{reminder_id}:{pending['session_id']}"
                    ),
                ),
                InlineKeyboardButton(
                    text="📅 Срок",
                    callback_data=(
                        f"group_reminder:edit_days:{service_id}:"
                        f"{reminder_id}:{pending['session_id']}"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🕒 Время",
                    callback_data=(
                        f"group_reminder:edit_time:{service_id}:"
                        f"{reminder_id}:{pending['session_id']}"
                    ),
                ),
                InlineKeyboardButton(
                    text="🔄 Выключить" if reminder["enabled"] else "🔄 Включить",
                    callback_data=(
                        f"group_reminder:toggle:{service_id}:"
                        f"{reminder_id}:{pending['session_id']}"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🗓 Период",
                    callback_data=(
                        f"group_reminder:period_menu:{service_id}:"
                        f"{reminder_id}:{pending['session_id']}"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🗑 Срок жизни",
                    callback_data=(
                        f"group_reminder:ttl_menu:{service_id}:"
                        f"{reminder_id}:{pending['session_id']}"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📌 Задача",
                    callback_data=(
                        f"group_reminder:task_menu:{service_id}:"
                        f"{reminder_id}:{pending['session_id']}"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🗑 Удалить",
                    callback_data=(
                        f"group_reminder:delete_prompt:{service_id}:"
                        f"{reminder_id}:{pending['session_id']}"
                    ),
                ),
            ],
        ]
        if reminder["body"]:
            buttons.append(
                [
                    InlineKeyboardButton(
                        text="🔄 Вернуть шаблон по умолчанию",
                        callback_data=(
                            f"group_reminder:reset_text:{service_id}:"
                            f"{reminder_id}:{pending['session_id']}"
                        ),
                    )
                ],
            )
        # Переход к соседним напоминаниям служения в порядке списка.
        reminder_ids = [
            item["id"] for item in notification_reminders(registry, pending)
        ]
        position = (
            reminder_ids.index(reminder_id) if reminder_id in reminder_ids else -1
        )
        neighbours = []
        if position > 0:
            neighbours.append(
                InlineKeyboardButton(
                    text="⬅️ Предыдущее",
                    callback_data=(
                        f"group_reminder:nav:{service_id}:"
                        f"{reminder_ids[position - 1]}:{pending['session_id']}"
                    ),
                )
            )
        if 0 <= position < len(reminder_ids) - 1:
            neighbours.append(
                InlineKeyboardButton(
                    text="➡️ Следующее",
                    callback_data=(
                        f"group_reminder:nav:{service_id}:"
                        f"{reminder_ids[position + 1]}:{pending['session_id']}"
                    ),
                )
            )
        if neighbours:
            buttons.append(neighbours)
            text += f"\n\n📋 Напоминание {position + 1} из {len(reminder_ids)}"
        buttons.append(
            [
                InlineKeyboardButton(
                    text="⬅️ К напоминаниям",
                    callback_data=(
                        f"group_reminder:back:{service_id}:"
                        f"{pending['session_id']}"
                    ),
                )
            ]
        )
        await _send_dialog(
            message,
            text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
            # Свой текст и соседи — до 13 кнопок: лимит по факту.
            _dialog_keyboard_limit=sum(len(row) for row in buttons),
            _dialog_keep_rows=True,
            parse_mode=None,
        )

    def send_now_snapshot(reminder: dict | None):
        """Что должно не измениться между предпросмотром и отправкой:
        напоминание (с периодом) и чат (тема) служения."""
        if reminder is None:
            return None
        service = service_registry().get_service(reminder["service_id"]) or {}
        return (
            reminder["service_id"], reminder["body"], reminder.get("task"),
            reminder["reminder_days"], reminder["reminder_time"],
            reminder.get("active_from"), reminder.get("active_until"),
            reminder.get("ttl_hours"),
            service.get("group_reminder_ttl_hours"),
            service.get("group_chat_id"), service.get("group_thread_id"), service.get("max_chat_id"),
            service_registry().resolve_group_text(reminder, service),
        )

    async def show_send_now_confirm(
        message: Message, actor_id: int, service_id: str, reminder_id: int
    ) -> None:
        """«📤 Отправить сейчас»: текст на ближайшую дату и подтверждение."""
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        service = registry.get_service(service_id) if registry else None
        loader = getattr(context, "get_group_reminder_preview", None)
        session_id = pending["session_id"]
        back = InlineKeyboardButton(
            text="⬅️ К напоминанию",
            callback_data=(
                f"group_reminder:nav:{service_id}:{reminder_id}:{session_id}"
            ),
        )
        result = None
        current = registry.get_group_reminder(reminder_id) if registry else None
        snapshot = send_now_snapshot(current)
        period_ended = current is not None and upcoming_group_reminder(
            registry, current, datetime.now(context.timezone)
        ) is None
        if callable(loader) and not period_ended:
            try:
                result = await loader(reminder_id, manual=True)
            except Exception:  # noqa: BLE001
                debug.exception("Не удалось подготовить отправку сейчас")
        reminder = registry.get_group_reminder(reminder_id) if registry else None
        if (
            pending_inputs.get(actor_id) is not pending
            or pending.get("step") != "group_reminder_card"
            or pending.get("reminder_id") != reminder_id
        ):
            return
        if reminder is None or reminder["service_id"] != service_id:
            text, rows = "⚠️ Напоминание больше не существует.", [[back]]
        elif service is None or not (service.get("group_chat_id") or service.get("max_chat_id")):
            text, rows = (
                "⚠️ У служения не привязан групповой чат — отправлять некуда.",
                [[back]],
            )
        elif period_ended:
            text, rows = (
                "⚠️ Период напоминания завершён — задайте новый период "
                "в «🗓 Период».",
                [[back]],
            )
        elif send_now_snapshot(reminder) != snapshot:
            text, rows = (
                "⚠️ Напоминание изменилось. Откройте предпросмотр заново.",
                [[back]],
            )
        elif not result or not result.get("has_data"):
            reason = (result or {}).get("error") or "Не удалось загрузить график."
            text, rows = f"⚠️ Сейчас отправить нельзя: {reason}", [[back]]
        elif not plain_text(result.get("text") or "").strip():
            text, rows = "⚠️ После подстановки полей текст пуст. Проверьте текст напоминания.", [[back]]
        elif service.get("group_chat_id") and visible_units(result["text"]) > TELEGRAM_TEXT_LIMIT:
            text, rows = (
                "⚠️ Сообщение длиннее лимита Telegram и не будет отправлено.",
                [[back]],
            )
        else:
            ttl_hours = reminder.get("ttl_hours")
            if ttl_hours is None:
                ttl_hours = service.get("group_reminder_ttl_hours")
            pending["send_now"] = {
                "request_id": secrets.token_hex(16),
                "reminder_id": reminder_id, "text": result["text"],
                "snapshot": snapshot,
                "event_date": result.get("event_date"),
                "source_sunday": result.get("source_sunday"),
                "assignment_weeks": result.get("assignment_weeks"),
                "assignment_source_sunday": result.get(
                    "assignment_source_sunday", result.get("source_sunday"),
                ),
                "period": result.get("period"),
                "ttl_hours": ttl_hours,
                "schedule_state": result.get("schedule_state"),
                "assignment_state": result.get("assignment_state"),
                "template": registry.resolve_group_text(reminder, service),
                "task": reminder.get("task"),
            }
            destinations = " и ".join(label for key, label in (
                ("group_chat_id", "Telegram"), ("max_chat_id", "MAX"),
            ) if service.get(key))
            deletion = (
                f"🗑 Удаление в Telegram: {group_reminder_ttl_text(reminder, service)}.\n\n"
                if service.get("group_chat_id") else ""
            )
            text = (
                f"📤 Отправить сейчас в {destinations}?\n\n"
                + (
                    f"📆 Период: {result['period']}\n\n"
                    if result.get("period")
                    else f"📅 Собрание: {result['date']}\n\n"
                )
                + deletion
                + "──────────────────\n\n"
                f"{result['text']}\n\n"
                + "".join(f"⚠️ {warning}\n" for warning in result.get("warnings", []))
                + "ℹ️ Запланированная отправка останется в силе."
            )
            rows = [[
                InlineKeyboardButton(
                    text="✅ Отправить",
                    callback_data=(
                        f"group_reminder:send_now_ok:{service_id}:"
                        f"{reminder_id}:{session_id}"
                    ),
                ),
                back,
            ]]
        await _send_dialog(
            message, text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_text_limit=4096,
            parse_mode=None,
        )

    async def show_group_reminder_period(
        message: Message, actor_id: int, service_id: str, reminder_id: int,
        active_from: date | None = None, *, pick_until: bool = False,
    ) -> None:
        """Период напоминания: сначала воскресенье начала, затем окончания."""
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        if pending is None or registry is None:
            await _send_dialog(message, "Настройка устарела.", parse_mode=None)
            return
        reminder = registry.get_group_reminder(reminder_id)
        if reminder is None or reminder["service_id"] != service_id:
            raise ValueError("Групповое напоминание больше не существует.")
        today = datetime.now(context.timezone).date()
        # Первое воскресенье, неделя которого ещё идёт: у задачи со своим
        # днём (вс +5) — до дня задачи.
        start = today - timedelta(days=reminder_day_offset(reminder))
        first = start + timedelta(days=(6 - start.weekday()) % 7)
        current_sunday = today - timedelta(days=(today.weekday() + 1) % 7)
        current_range = schedule_plan.approved_range_week(
            registry, service_id, current_sunday,
        )
        if (
            current_range is not None
            and (not reminder.get("task") or reminder["task"] == current_range[1])
            and current_sunday + timedelta(days=current_range[0][1]) >= today
        ):
            first = min(first, current_sunday)
        if pick_until:
            start = max(first, active_from or first)
            choices = [start + timedelta(weeks=week) for week in range(12)]
            title = (
                f"🗓 Период · по какое воскресенье?\n"
                f"Начало: {f'{active_from:%d.%m.%Y}' if active_from else 'сразу'}"
            )
            open_label = "♾ Без окончания"
        else:
            choices = [first + timedelta(weeks=week) for week in range(9)]
            title = (
                f"🗓 Период напоминания\nСейчас: {period_text(reminder, today, registry)}"
                "\n\nС какого воскресенья отправлять?"
            )
            open_label = "▶️ Сразу"
        pending["step"] = "group_reminder_period"
        pending["reminder_id"] = reminder_id
        pending["period_choices"] = choices
        pending["period_from"] = active_from
        pending["period_pick_until"] = pick_until
        action = "period_until" if pick_until else "period_from"
        session = pending["session_id"]
        # Номер воскресенья вместе с напоминанием: кнопка с экрана другого
        # напоминания не изменит текущее.
        def choice_data(index: int) -> str:
            value = reminder_id * PERIOD_CHOICE_BASE + index
            return f"group_reminder:{action}:{service_id}:{value}:{session}"

        buttons = [
            InlineKeyboardButton(text=f"🗓 {day:%d.%m}", callback_data=choice_data(index))
            for index, day in enumerate(choices, start=1)
        ]
        rows = [[
            InlineKeyboardButton(text=open_label, callback_data=choice_data(0))
        ]]
        rows.extend(buttons[index:index + 3] for index in range(0, len(buttons), 3))
        rows.append([
            InlineKeyboardButton(
                text="✏️ Ввести вручную",
                callback_data=(
                    f"group_reminder:period_input:{service_id}:"
                    f"{reminder_id}:{session}"
                ),
            ),
            InlineKeyboardButton(
                text="♾ Без периода",
                callback_data=(
                    f"group_reminder:period_clear:{service_id}:"
                    f"{reminder_id}:{session}"
                ),
            ),
        ])
        rows.append([
            InlineKeyboardButton(
                text="⬅️ К напоминанию",
                callback_data=f"group_reminder:back:{service_id}:{session}",
            )
        ])
        # Даты — сетка по 3 в ряд на одном экране, без страниц.
        await _send_dialog(
            message,
            title + "\nℹ️ Вне периода напоминание не отправляется, после "
            "окончания выключается.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode=None,
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
        )

    async def show_group_reminder_tasks(
        message: Message, actor_id: int, service_id: str, reminder_id: int
    ) -> None:
        """Выбор задачи напоминания: все задачи или одна задача служения."""
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        if pending is None or registry is None:
            await _send_dialog(message, "Настройка устарела.", parse_mode=None)
            return
        choices = [
            (task["name"], int(task["key"]) if "key" in task else None)
            for task in registry.task_picker_rows(service_id) if task["enabled"]
        ]
        # Indices are only meaningful for this exact list and reminder.
        pending["session_id"] = secrets.token_urlsafe(9)
        pending["step"] = "group_reminder_task"
        pending["reminder_id"] = reminder_id
        pending["task_choices"] = choices
        rows = [[
            InlineKeyboardButton(
                text="📋 Все задачи",
                callback_data=(
                    f"group_reminder:task_pick:{service_id}:0:"
                    f"{pending['session_id']}"
                ),
            )
        ]]
        rows.extend(
            [InlineKeyboardButton(
                text=f"{task_emoji(task)} {task}"[:60],
                callback_data=(
                    f"group_reminder:task_pick:{service_id}:{index}:"
                    f"{pending['session_id']}"
                ),
            )]
            for index, (task, _) in enumerate(choices, start=1)
        )
        rows.append([
            InlineKeyboardButton(
                text="⬅️ К напоминанию",
                callback_data=(
                    f"group_reminder:back:{service_id}:{pending['session_id']}"
                ),
            )
        ])
        await _send_dialog(
            message,
            "📌 Задача напоминания\n"
            "ℹ️ Для одной задачи в шаблоне доступны {task} и "
            "{task_responsibles}; если на дату никто не назначен, "
            "напоминание не отправляется, админ получает ⚠️.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode=None,
        )

    async def enter_default_template(
        message: Message, actor_id: int, service_id: str
    ) -> None:
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        service = registry.get_service(service_id) if registry else None
        if (
            pending is None
            or pending.get("operation") != "service_notify"
            or pending.get("service_id") != service_id
            or service is None
        ):
            await _send_dialog(message, "Настройка устарела.", parse_mode=None)
            return
        pending["step"] = "default_template"
        group_template = pending.get(
            "group_template", service["group_template"]
        )
        current_template = (
            group_template or "Используется встроенный шаблон."
        )
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✏️ Изменить",
                        callback_data=(
                            f"group_reminder:edit_default:{service_id}:"
                            f"{pending['session_id']}"
                        ),
                    ),
                    InlineKeyboardButton(
                        text="👁 Предпросмотр",
                        callback_data=(
                            f"group_reminder:tpl_preview:{service_id}:"
                            f"{pending['session_id']}"
                        ),
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="🔄 Вернуть встроенный",
                        callback_data=(
                            f"group_reminder:reset_default:{service_id}:"
                            f"{pending['session_id']}"
                        ),
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="⬅️ К настройкам",
                        callback_data=(
                            f"group_reminder:root_back:{service_id}:"
                            f"{pending['session_id']}"
                        ),
                    )
                ],
            ]
        )
        await _send_dialog(
            message,
            f"📝 {service_label(service)} · шаблон по умолчанию\n\n"
            "ℹ️ Используется напоминаниями, у которых не задан свой текст.\n\n"
            f"Текущий текст:\n{current_template}",
            reply_markup=keyboard,
            parse_mode=None,
        )

    async def enter_admin_report_template(
        message: Message, actor_id: int, service_id: str
    ) -> None:
        """Шаблон отчёта админам после группового напоминания (этап 3.2)."""
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        service = registry.get_service(service_id) if registry else None
        if (
            pending is None
            or pending.get("operation") != "service_notify"
            or pending.get("service_id") != service_id
            or service is None
        ):
            await _send_dialog(message, "Настройка устарела.", parse_mode=None)
            return
        pending["step"] = "admin_report"
        template = pending.get("admin_report_template")
        current = template or (
            "Используется встроенный шаблон:\n" + DEFAULT_ADMIN_REPORT_TEMPLATE
        )
        session_id = pending["session_id"]
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✏️ Изменить",
                        callback_data=(
                            f"group_reminder:edit_report:{service_id}:"
                            f"{session_id}"
                        ),
                    ),
                    InlineKeyboardButton(
                        text="👁 Предпросмотр",
                        callback_data=(
                            f"group_reminder:tpl_preview:{service_id}:"
                            f"{session_id}"
                        ),
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="🔄 Вернуть встроенный",
                        callback_data=(
                            f"group_reminder:reset_report:{service_id}:"
                            f"{session_id}"
                        ),
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="⬅️ К настройкам",
                        callback_data=(
                            f"group_reminder:root_back:{service_id}:"
                            f"{session_id}"
                        ),
                    )
                ],
            ]
        )
        await _send_dialog(
            message,
            f"📋 {service_label(service)} · отчёт админам\n\n"
            "ℹ️ Приходит админам служения в личный чат после группового "
            "напоминания и обновляется, когда участники отвечают "
            "«Принял» или «Не смогу».\n\n"
            f"Текущий текст:\n{current}",
            reply_markup=keyboard,
            parse_mode=None,
        )

    async def show_template_preview(
        callback: CallbackQuery, actor_id: int, service_id: str,
        session_id: str,
    ) -> None:
        """Шаблон по умолчанию или отчёт админам на ближайшее воскресенье;
        несохранённый черновик показывается так, как будет отправлен."""
        pending = pending_inputs.get(actor_id)
        step = pending.get("step") if pending else None
        if step not in {"default_template", "admin_report"}:
            await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
            return
        await _answer_callback(callback)
        registry = service_registry()
        service = registry.get_service(service_id) if registry else None
        if service is None:
            await _send_dialog(
                callback.message, "Служение не найдено.", parse_mode=None
            )
            return
        if step == "admin_report":
            kind, title = "report", "отчёт админам"
            template = pending.get("admin_report_template")
        else:
            kind, title = "default", "шаблон по умолчанию"
            template = pending.get("group_template", service["group_template"])
        request_id = secrets.token_urlsafe(12)
        pending["step"] = "template_preview"
        pending["template_preview_kind"] = kind
        pending["preview_request_id"] = request_id

        def is_current() -> bool:
            active = pending_inputs.get(actor_id)
            return (
                active is pending
                and active.get("session_id") == session_id
                and active.get("step") == "template_preview"
                and active.get("preview_request_id") == request_id
            )

        await _send_dialog(
            callback.message,
            "⏳ Загружаю данные графика для предпросмотра...",
            parse_mode=None,
        )
        loader = getattr(context, "get_template_preview", None)
        result = None
        if callable(loader):
            try:
                result = await loader(service_id, kind, template)
            except Exception:
                debug.exception("Не удалось подготовить предпросмотр шаблона")
        if not is_current():
            return
        if result is None:
            result = {"error": "Не удалось загрузить график. Попробуйте позже."}
        text = (
            f"👁 Предпросмотр · {service_label(service)} · {title}\n\n"
            f"📅 Собрание: {result.get('date', '—')}\n\n"
            "──────────────────\n\n"
        )
        if result.get("error"):
            text += f"⚠️ {result['error']}"
        else:
            preview_text = result.get("text") or "⚪ Текст пуст."
            chunks = _telegram_text_chunks(preview_text, limit=3800)
            if len(chunks) > 1:
                preview_text = chunks[0] + "\n... (текст обрезан)"
            text += preview_text
            text += "".join(
                f"\n\n⚠️ {warning}" for warning in result.get("warnings", [])
            )
        await _send_dialog(
            callback.message,
            text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="⬅️ К шаблону",
                    callback_data=(
                        f"group_reminder:tpl_back:{service_id}:{session_id}"
                    ),
                )
            ]]),
            _dialog_text_limit=4096,
            parse_mode=None,
        )

    def notification_edit_controls(
        service_id: str, session_id: str
    ) -> InlineKeyboardMarkup:
        rows = []
        pending = next((
            item for item in pending_inputs.values()
            if item.get("session_id") == session_id
            and item.get("service_id") == service_id
        ), None)
        if pending and pending.get("step") in {
            "group_reminder_new_text", "group_reminder_text",
            "group_default_text", "group_template",
        }:
            rows.append([InlineKeyboardButton(
                text="🔗 Назначения другого служения",
                callback_data=f"afield:{session_id}:open",
            )])
        return InlineKeyboardMarkup(
            inline_keyboard=rows + [[
                InlineKeyboardButton(
                    text="⬅️ Назад без изменения",
                    callback_data=f"notify_back:{service_id}:{session_id}",
                )
            ]]
        )

    @admin_router.callback_query(F.data.startswith("afield:"))
    async def on_assignment_field(callback: CallbackQuery) -> None:
        from .assignment_fields import assignment_field

        if (
            not callback.from_user or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback)
            return
        parts = callback.data.split(":")
        pending = pending_inputs.get(callback.from_user.id)
        registry = service_registry()
        if (
            len(parts) not in {3, 5} or not pending or registry is None
            or pending.get("operation") != "service_notify"
            or pending.get("session_id") != parts[1]
            or pending.get("step") not in {
                "group_reminder_new_text", "group_reminder_text",
                "group_default_text", "group_template",
            }
        ):
            await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
            return
        try:
            if not is_service_admin(callback.from_user.id, pending["service_id"]):
                raise PermissionError("Недостаточно прав.")
            picker = pending.get("assignment_picker")
            if len(parts) == 3:
                if parts[2] != "open":
                    raise ValueError("Этот экран уже устарел.")
                picker = {
                    "step": pending["step"], "token": secrets.token_hex(4),
                    "services": ordered_services([
                        service for service in registry.list_services()
                        if service["enabled"] and service["id"] != pending["service_id"]
                    ]),
                    "stage": "services",
                }
                pending["assignment_picker"] = picker
            elif (
                not picker or parts[2] != picker["token"]
                or picker["step"] != pending["step"]
            ):
                raise ValueError("Этот экран уже устарел.")
            else:
                action, raw_index = parts[3:]
                index = int(raw_index)
                if action == "service" and picker["stage"] == "services":
                    if not 0 <= index < len(picker["services"]):
                        raise ValueError("Этот экран уже устарел.")
                    source = picker["services"][index]
                    choices = [item for item in registry.task_picker_rows(source["id"])
                               if item["enabled"]]
                    picker.update(
                        source=source, tasks=[item["name"] for item in choices], stage="tasks",
                        issue_ids=[int(item["key"]) if "key" in item else None for item in choices],
                        token=secrets.token_hex(4),
                    )
                elif action == "task" and picker["stage"] == "tasks":
                    if not 0 <= index <= len(picker["tasks"]):
                        raise ValueError("Этот экран уже устарел.")
                    task = picker["tasks"][index - 1] if index else None
                    issue_id = picker["issue_ids"][index - 1] if index else None
                    value = assignment_field(picker["source"]["id"], task, issue_id=issue_id)
                    pending.pop("assignment_picker", None)
                    await _send_dialog(
                        callback.message,
                        "Скопируйте поле в нужное место шаблона и отправьте "
                        "полный текст сообщения:\n\n" + ui_code(value)
                        + "\n\nЗадача — ответственный — дата; только на день "
                        "отправки и позже. Если график другого служения "
                        "не утверждён или никто не назначен, поле будет пустым."
                        "\nТекущий текст и настройки пока не изменены.",
                        reply_markup=notification_edit_controls(
                            pending["service_id"], pending["session_id"],
                        ),
                        parse_mode=None,
                    )
                    await _answer_callback(callback)
                    return
                else:
                    raise ValueError("Этот экран уже устарел.")
            prefix = f"afield:{pending['session_id']}:{picker['token']}"
            if picker["stage"] == "services":
                rows = [[InlineKeyboardButton(
                    text=service["name"], callback_data=f"{prefix}:service:{index}",
                )] for index, service in enumerate(picker["services"])]
                text = (
                    "🔗 Выберите служение, чьи назначения добавить в шаблон."
                    if rows else
                    "⚪ Других включённых служений пока нет. Настройте нужное "
                    "служение и вернитесь к редактированию текста."
                )
            else:
                rows = [[InlineKeyboardButton(
                    text="Все задачи", callback_data=f"{prefix}:task:0",
                )]] + [[InlineKeyboardButton(
                    text=task, callback_data=f"{prefix}:task:{index}",
                )] for index, task in enumerate(picker["tasks"], 1)]
                rows.append([InlineKeyboardButton(
                    text="⬅️ К служениям",
                    callback_data=f"afield:{pending['session_id']}:open",
                )])
                text = f"🔗 {picker['source']['name']} — выберите задачи."
            rows.extend(notification_edit_controls(
                pending["service_id"], pending["session_id"],
            ).inline_keyboard[-1:])
            await _send_dialog(
                callback.message, text, reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=rows,
                ), parse_mode=None,
            )
        except (ValueError, PermissionError) as exc:
            await _answer_callback(callback, f"⚠️ {exc}")
            return
        except sqlite3.Error:
            debug.exception("Не удалось выбрать поле назначений")
            await _answer_callback(callback, "❌ Не удалось прочитать назначения.")
            return
        await _answer_callback(callback)

    async def show_service_tasks(
        message: Message, actor_id: int, service_id: str,
        notice: str | None = None,
    ) -> None:
        """Tasks and their notification settings for service administrators."""
        registry = service_registry()
        service = service_by_id(registry, service_id) if registry else None
        if service is None:
            await _send_dialog(message, "Служение не найдено.", parse_mode=None)
            return
        await clean_and_clear_pending_actor(actor_id)
        session_id = secrets.token_urlsafe(9)
        pending_inputs[actor_id] = {
            "operation": "service_tasks",
            "service_id": service_id,
            "session_id": session_id,
            "step": "tasks",
        }
        tasks = registry.task_picker_rows(service_id)
        pending_inputs[actor_id]["task_ids"] = {
            item["position"]: int(item["key"]) for item in tasks if "key" in item
        }
        members = registry.list_service_members(service_id)
        contacts = registry.list_responsible_contacts(actor_id, service_id)
        short_names = registry.service_display_names(service_id)
        lines = [f"📋 {service_label(service)} · задачи", ""]
        if tasks:
            for task in tasks:
                status = "🟢" if task["enabled"] else "🔴"
                aliases = (
                    f" · также: {', '.join(task['aliases'])}"
                    if task["aliases"] else ""
                )
                off = "" if task["enabled"] else " · выключена"
                people = (
                    f" · 👥 {people_label(task)}"
                    if task["people_max"] > 1 else ""
                )
                own_day = (
                    f" · 📅 {member_day_label(task['day_offset'])}"
                    if task["day_offset"] is not None else ""
                )
                linked = " · 🔗" if task["same_week"] else ""
                difficulty = f" · ⚖️ {task['difficulty']}"
                lines.append(
                    f"{status} {task_emoji(task['name'])} {task['name'].lower()}"
                    f"{people}{own_day}{linked}{difficulty}{off}{aliases}"
                )
                assigned = [
                    dict(person) for person in members if task["name"] in person["tasks"]
                ]
                for contact in contacts:
                    if contact["task"] != task["name"] or any(
                        person.get("telegram_id") == contact["telegram_id"]
                        for person in assigned
                    ):
                        continue
                    matches = [
                        person for person in assigned
                        if person["name"] == contact["name"] and not person.get("telegram_id")
                    ]
                    matching_contacts = [
                        item for item in contacts
                        if item["task"] == contact["task"] and item["name"] == contact["name"]
                    ]
                    if len(matches) == len(matching_contacts) == 1:
                        matches[0]["telegram_id"] = contact["telegram_id"]
                    else:
                        assigned.append(contact)
                for person in sorted(assigned, key=lambda item: item["name"].casefold()):
                    short = short_names.get(person["name"]) or person["name"]
                    lines.append(
                        f"   {person['name']} "
                        f"({user_link(person.get('telegram_id'), short)})"
                    )
                lines.append("")
            lines += [
                "",
                "ℹ️ Выберите задачу для настройки и напоминаний. "
                "«Напоминания» — общие напоминания без привязки к задаче.",
            ]
        else:
            lines.append(
                "⚪ задачи не заданы · в графике и напоминаниях служение "
                "без деления на задачи"
            )
        if notice:
            lines = [notice, ""] + lines
        buttons = [
            InlineKeyboardButton(
                text=f"{'🟢' if task['enabled'] else '🔴'} "
                + {
                    "монтаж проповеди (видео)": "монтаж видео",
                    "аудиоверсия проповеди": "аудио",
                }.get(task["name"].lower(), task["name"].lower())[:56],
                callback_data=(
                    f"svc_tasks:card:{service_id}:{task['position']}:"
                    f"{session_id}"
                ),
            )
            for task in tasks
        ]
        rows = layout_buttons(buttons) if buttons else []
        rows.append([InlineKeyboardButton(
            text="⏰ Напоминания",
            callback_data=f"svc_tasks:notify:{service_id}:s:{session_id}",
        ), InlineKeyboardButton(
                text="➕ Новая задача",
                callback_data=f"svc_tasks:add:{service_id}:{session_id}",
            )])
        if any(task["enabled"] for task in tasks):
            rows.append([InlineKeyboardButton(
                    text="🔗 В одну неделю",
                    callback_data=f"svc_tasks:week:{service_id}:{session_id}",
                )])
        rows.append([
            InlineKeyboardButton(
                text="⬅️ К карточке",
                callback_data=f"service:service_settings:{service_id}",
            ),
            InlineKeyboardButton(
                text="❓ Справка", callback_data=f"svc_tasks:help:{service_id}:{session_id}",
            ),
        ])
        await _send_dialog(
            message,
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            _dialog_keep_rows=True,
            parse_mode=None,
        )

    async def show_service_task_card(
        message: Message, actor_id: int, service_id: str, task: dict,
    ) -> None:
        pending = pending_inputs[actor_id]
        pending["step"] = "task_card"
        pending["task_position"] = task["position"]
        session_id = pending["session_id"]
        task_suffix = f"{service_id}:{task['position']}:{session_id}"
        show_label = task["show_schedule_label"]
        await _send_dialog(
            message,
            f"📋 {task['name'].lower()}\n\n"
            f"Статус: {'🟢 включена' if task['enabled'] else '🔴 выключена'}.\n"
            + dependency_editor.describe(
                task["name"], dependency_editor.current(service_registry().list_service_tasks(service_id)),
            ) + "\n" +
            f"Сложность для повторных назначений: {task['difficulty']} из 3.\n"
            "Выключенные задачи не читаются из графика. "
            "Для настройки напоминаний сначала включите задачу.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text="⏸ Выключить" if task["enabled"] else "▶️ Включить",
                    callback_data=f"svc_tasks:tog:{task_suffix}",
                ), InlineKeyboardButton(
                    text="👥 Команда",
                    callback_data=f"svc_tasks:team:{task_suffix}",
                )],
                [InlineKeyboardButton(
                    text="📅 День",
                    callback_data=f"svc_tasks:dpick:{task_suffix}",
                ), InlineKeyboardButton(
                    text="🔗 Связь",
                    callback_data=f"svc_tasks:dep:{service_id}:{session_id}",
                ), InlineKeyboardButton(
                    text="⚖️ Сложность",
                    callback_data=f"svc_tasks:level:{task_suffix}",
                )],
                [InlineKeyboardButton(
                    text=f"🏷 Обозначать: {'да' if show_label else 'нет'}",
                    callback_data=(
                        f"svc_tasks:label:{service_id}:{task['position']}:"
                        f"{int(not show_label)}:{session_id}"
                    ),
                ), InlineKeyboardButton(
                    text="⏰ Тексты",
                    callback_data=f"svc_tasks:notify:{task_suffix}",
                )],
                [InlineKeyboardButton(
                    text="⬅️ К задачам",
                    callback_data=f"svc_tasks:open:{service_id}",
                ), InlineKeyboardButton(
                    text="❓ Справка",
                    callback_data=f"svc_tasks:cardhelp:{task_suffix}",
                )],
            ]),
            _dialog_keep_rows=True, _dialog_keyboard_limit=9, parse_mode=None,
        )

    async def show_task_difficulty(
        message: Message, actor_id: int, service_id: str, task: dict,
    ) -> None:
        pending = pending_inputs[actor_id]
        pending["step"] = "task_difficulty"
        pending["task_position"] = task["position"]
        session_id = pending["session_id"]
        labels = {1: "обычная", 2: "повышенная", 3: "высокая"}
        rows = [[InlineKeyboardButton(
            text=(
                f"{'✅' if task['difficulty'] == level else '⚖️'} "
                f"{level} · {labels[level]}"
            ),
            callback_data=(
                f"svc_tasks:lset:{service_id}:{task['position']}:"
                f"{level}:{session_id}"
            ),
        )] for level in (1, 2, 3)]
        rows.append([InlineKeyboardButton(
            text="⬅️ К задаче",
            callback_data=(
                f"svc_tasks:card:{service_id}:{task['position']}:"
                f"{session_id}"
            ),
        )])
        await _send_dialog(
            message,
            f"⚖️ Сложность · {task['name']}\n\n"
            "Чем выше значение, тем сильнее график избегает повторно "
            "назначать человека на эту задачу в одном месяце. Это предпочтение, "
            "а не запрет: если обязательное место иначе останется пустым, "
            "повтор возможен. Личный месячный лимит участника важнее.\n\n"
            "У людей с личным месячным лимитом эта настройка не применяется.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode=None,
        )

    async def show_task_dependency(message, actor_id, service_id, page=None):
        registry = service_registry()
        pending = pending_inputs[actor_id]
        tasks = registry.list_service_tasks(service_id)
        task = next(
            (item for item in tasks if item["position"] == pending["task_position"]), None,
        )
        if task is None:
            raise ValueError("Задача больше не существует — откройте список заново.")
        pending["step"] = "task_dependency"
        state = pending["dependency"]
        selected = state["selected"]
        session = pending["session_id"] = secrets.token_urlsafe(9)

        def button(label, action, arg=None):
            suffix = "" if arg is None else f":{arg}"
            return InlineKeyboardButton(
                text=label, callback_data=f"svc_tasks:{action}:{service_id}{suffix}:{session}",
            )

        choices = [item for item in tasks if item["name"] != task["name"] and item["enabled"]]
        page = max(0, min(state["page"], max(0, (len(choices) - 1) // 3)))
        rows = layout_buttons([
            button(("✅ " if item["name"] in selected else "⬜ ") + item["name"],
                   "danchor", item["position"])
            for item in choices[page * 3:(page + 1) * 3]
        ])
        if len(choices) > 3:
            rows.append([button("⬅️ Стр.", "dpage", max(0, page - 1)),
                         button("➡️ Стр.", "dpage", page + 1)])
        rows.append([button("Сделать основной" if state["as_duty"] else "Сделать зависимой", "dflip")])
        rows.extend([[button(("✅ " if state["mode"] == value else "⬜ ") + label, "dmode", value)]
                     for value, label in dependency_editor.MODES.items()])
        rows.append([button("✅ Сохранить", "dsave")])
        before = state["before"]
        if before and (task["name"] == before[0] or task["name"] in before[1]):
            rows.append([button("Убрать зависимость", "dclear")])
        rows.append([button("⬅️ К задаче", "dback")])
        prompt = ("Выберите одну или несколько основных задач."
                  if state["as_duty"] else "Какая задача зависит от этой основной задачи?")
        lines = [f"🔗 {task['name']} › Связь", prompt]
        if before:
            lines.append(f"Сейчас «{before[0]}» зависит от " + ", ".join(before[1]) + ".")
        proposed = dependency_editor.proposal(state)
        if proposed:
            duty, anchors = proposed
            lines.append(f"После сохранения «{duty}» зависит от " + ", ".join(anchors) + ".")
        lines.extend(["", "Желательная — бот предпочитает участника смены, но может назначить другого.",
                      "Обязательная — только участник смены. Для обеих нужен допуск."])
        if state["mode"] is None:
            lines.append("Пока действует прежнее правило. Выберите режим для перехода.")
        lines.append("После сохранения проверьте график и утвердите изменения. "
                     "Уже утверждённые назначения автоматически не меняются.")
        await _send_dialog(
            message, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True, _dialog_keyboard_limit=sum(len(row) for row in rows),
            parse_mode=None,
        )

    def event_note_state(actor_id, **values):
        state = {
            "operation": "event_note", "service_id": "assembly",
            "token": secrets.token_hex(4), **values,
        }
        pending_inputs[actor_id] = state
        return state

    def event_note_button(label, action, state, value=""):
        return InlineKeyboardButton(
            text=label,
            callback_data=f"evn:{action}:{state['token']}:{value}",
        )

    async def show_event_note_month(message, actor_id, month=None):
        month = month or datetime.now(context.timezone).date().replace(day=1)
        state = event_note_state(actor_id, month=month.isoformat())
        rows = layout_buttons([
            event_note_button(
                f"📝 {day:%d.%m}", "day", state, day.isoformat(),
            )
            for day in (
                date.fromisoformat(value)
                for value in schedule_plan.free_run("assembly", month.year, month.month)["dates"]
            )
        ])
        rows.append([
            event_note_button("⬅️ Месяц", "month", state,
                              (month - timedelta(days=1)).replace(day=1).isoformat()),
            event_note_button("➡️ Месяц", "month", state,
                              (month_end(month.year, month.month) + timedelta(days=1)).isoformat()),
        ])
        rows.append([InlineKeyboardButton(
            text="⬅️ К настройкам Собрания",
            callback_data="service:service_setup:assembly",
        )])
        await _send_dialog(
            message, f"СОБРАНИЕ › Заметки › {month_title(month.year, month.month)}\n\n"
            "Выберите воскресное событие. Для отдельной отправки в чаты "
            "служений задайте дату и время и опубликуйте заметку.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            parse_mode=None,
        )

    async def show_event_note_detail(message, actor_id, sunday, notice=""):
        note = service_registry().get_event_note(sunday)
        state = event_note_state(
            actor_id, event_sunday=sunday,
            revision=note["revision"] if note else 0,
            targets=note["draft_targets"] if note else None,
        )
        targets = state["targets"]
        names = {item["id"]: item["name"] for item in service_registry().list_services()}
        audience = "все служения" if targets is None else ", ".join(
            names.get(item, item) for item in targets
        )
        send_at = note.get("draft_send_at") if note else None
        published_at = note.get("published_send_at") if note else None
        def display_send_at(value):
            return datetime.fromisoformat(value).strftime("%d.%m.%Y в %H:%M") if value else "не задано"
        text = (
            f"СОБРАНИЕ › Заметка › {date.fromisoformat(sunday):%d.%m.%Y}\n\n"
            f"{notice}\n\n" if notice else
            f"СОБРАНИЕ › Заметка › {date.fromisoformat(sunday):%d.%m.%Y}\n\n"
        )
        text += (
            f"Статус: {'опубликована' if note and note['published'] else 'черновик'}.\n"
            f"Адресаты черновика: {audience}.\n\n"
            f"Отправка черновика: {display_send_at(send_at)}.\n"
            f"Отправка опубликованной заметки: {display_send_at(published_at)}.\n\n"
            + (note["draft_body"] if note else "Текста пока нет. Нажмите «Изменить текст».")
            + "\n\nИзменения вступают в силу после публикации. "
              "Уже доставленная заметка повторно в тот же чат не отправляется."
        )
        buttons = [
            event_note_button("✏️ Изменить текст", "text", state),
            event_note_button("👥 Адресаты", "targets", state),
            event_note_button("🕒 Время отправки", "schedule", state),
            event_note_button("👁 Предпросмотр", "preview", state),
            event_note_button("✅ Опубликовать", "publish", state),
        ]
        if note and note["published"]:
            buttons.append(event_note_button("⛔ Снять с публикации", "unpublish", state))
        buttons.append(event_note_button("⬅️ К датам", "dates", state))
        await _send_dialog(
            message, text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[item] for item in buttons]),
            _dialog_keep_rows=True, _dialog_keyboard_limit=len(buttons),
            parse_mode=None,
        )

    async def show_event_note_targets(message, actor_id, page=0):
        state = pending_inputs[actor_id]
        selected = state["targets"]
        known = {item["id"]: item for item in service_registry().list_services()}
        services = [item for item in known.values() if item["enabled"]]
        services += [
            {"id": service_id, "name": known.get(service_id, {}).get("name", service_id),
             "enabled": False}
            for service_id in selected or []
            if service_id not in known or not known[service_id]["enabled"]
        ]
        state["token"] = secrets.token_hex(4)
        state["step"] = "targets"
        page = max(0, min(page, (len(services) - 1) // 5))
        state["page"] = page
        rows = [[event_note_button(
            ("✅ " if selected is None or item["id"] in selected else "⬜ ") + item["name"]
            + (" (недоступно — убрать)" if not item["enabled"] else ""),
            "target", state, item["id"],
        )] for item in services[page * 5:(page + 1) * 5]]
        if len(services) > 5:
            rows.append([
                event_note_button("⬅️ Стр.", "page", state, str(max(0, page - 1))),
                event_note_button("➡️ Стр.", "page", state, str(page + 1)),
            ])
        rows += [
            [event_note_button("🌐 Все служения", "all", state)],
            [event_note_button("✅ Сохранить адресатов", "targetsok", state)],
            [event_note_button("⬅️ К заметке", "edit", state)],
        ]
        await _send_dialog(
            message, "СОБРАНИЕ › Заметка › Адресаты\n\n"
            "Выберите служения. «Все служения» включает и добавленные в будущем. "
            "Недоступных сохранённых адресатов можно убрать. "
            "Адресаты сохранятся в черновике; публикация — отдельным действием.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            parse_mode=None,
        )

    @admin_router.callback_query(F.data.startswith("evn:"))
    async def on_event_notes(callback: CallbackQuery) -> None:
        if (not callback.from_user or not callback.message
                or callback.message.chat.type != ChatType.PRIVATE):
            await _answer_callback(callback)
            return
        actor_id = callback.from_user.id
        registry = service_registry()
        try:
            if registry is None or not is_service_admin(actor_id, "assembly"):
                raise PermissionError("Заметки доступны администраторам Собрания.")
            if callback.data == "evn:home":
                await clean_and_clear_pending_actor(actor_id)
                await show_event_note_month(callback.message, actor_id)
            else:
                parts = callback.data.split(":")
                state = pending_inputs.get(actor_id) or {}
                if (len(parts) != 4 or state.get("operation") not in
                        {"event_note", "event_note_input", "event_note_schedule_input"}
                        or state.get("token") != parts[2]):
                    raise ValueError("Этот экран устарел. Откройте заметки заново.")
                _, action, _, value = parts
                sunday = state.get("event_sunday")
                if action == "month":
                    await show_event_note_month(callback.message, actor_id, date.fromisoformat(value))
                elif action == "day":
                    await show_event_note_detail(callback.message, actor_id, value)
                elif action == "dates":
                    await show_event_note_month(
                        callback.message, actor_id, date.fromisoformat(sunday).replace(day=1),
                    )
                elif action == "edit":
                    await show_event_note_detail(callback.message, actor_id, sunday)
                elif action == "text":
                    state.update(operation="event_note_input", token=secrets.token_hex(4))
                    await _send_dialog(
                        callback.message, "Отправьте текст заметки (до 2000 символов).\n"
                        "Например: «После собрания общение в большом зале».\n"
                        "Это текст без автоматических упоминаний людей.",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            event_note_button("⬅️ К заметке", "edit", state),
                        ]]), parse_mode=None,
                    )
                elif action == "schedule":
                    if not registry.get_event_note(sunday):
                        raise ValueError("Сначала сохраните текст заметки.")
                    state.update(operation="event_note_schedule_input", token=secrets.token_hex(4))
                    await _send_dialog(
                        callback.message,
                        "Введите дату и время отправки в часовом поясе бота: "
                        "ДД.ММ.ГГГГ ЧЧ:ММ. Например: 18.11.2026 19:00.\n"
                        "Отправка должна быть в будущем и не позже дня собрания.\n"
                        "Для отключения отдельной отправки введите «нет».",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            event_note_button("⬅️ К заметке", "edit", state),
                        ]]), parse_mode=None,
                    )
                elif action in {"targets", "target", "all", "page"}:
                    if action == "target":
                        available = {item["id"] for item in registry.list_services() if item["enabled"]}
                        if value not in available and value not in (state["targets"] or []):
                            raise ValueError("Служение недоступно — откройте заметку заново.")
                        selected = set(available if state["targets"] is None else state["targets"])
                        selected.symmetric_difference_update({value})
                        state["targets"] = sorted(selected)
                    elif action == "all":
                        state["targets"] = None
                    await show_event_note_targets(
                        callback.message, actor_id, int(value) if action == "page" else state.get("page", 0),
                    )
                elif action == "targetsok":
                    note = registry.get_event_note(sunday)
                    if not note:
                        raise ValueError("Сначала сохраните текст заметки.")
                    registry.save_event_note_draft(
                        actor_id, sunday, note["draft_body"], state["targets"],
                        expected_revision=state["revision"],
                    )
                    await show_event_note_detail(callback.message, actor_id, sunday, "Адресаты сохранены в черновике.")
                elif action == "preview":
                    note = registry.get_event_note(sunday)
                    state["token"] = secrets.token_hex(4)
                    await _send_dialog(
                        callback.message,
                        "👁 Черновик:\n" + (note["draft_body"] if note else "Нет текста.")
                        + "\n\nСейчас опубликовано:\n"
                        + (note["published_body"] if note and note["published"] else "Не опубликовано."),
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            event_note_button("⬅️ К заметке", "edit", state),
                        ]]), parse_mode=None,
                    )
                elif action in {"publish", "unpublish"}:
                    state["token"] = secrets.token_hex(4)
                    state["step"] = action
                    await _send_dialog(
                        callback.message,
                        ("Опубликовать черновик для выбранных служений?"
                         if action == "publish" else "Убрать заметку из будущих напоминаний?")
                        + "\nЕсли задано время, сообщение будет отправлено в чаты "
                          "по расписанию. Уже доставленные сообщения не изменятся "
                          "и повторно не отправятся.",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                            [event_note_button("✅ Подтвердить", action + "ok", state)],
                            [event_note_button("⬅️ К заметке", "edit", state)],
                        ]), parse_mode=None,
                    )
                elif action in {"publishok", "unpublishok"}:
                    if state.get("step") != action[:-2]:
                        raise ValueError("Подтверждение устарело.")
                    if action == "publishok":
                        note = registry.get_event_note(sunday)
                        send_at = note.get("draft_send_at") if note else None
                        now = datetime.now(context.timezone)
                        previous_schedule = (
                            note and note["published"]
                            and send_at == note["published_send_at"]
                            and now.date() <= date.fromisoformat(sunday)
                        )
                        if send_at and not previous_schedule and datetime.fromisoformat(
                            send_at
                        ).replace(tzinfo=context.timezone) <= now:
                            raise ValueError("Время отправки прошло. Укажите новое время.")
                    method = registry.publish_event_note if action == "publishok" else registry.unpublish_event_note
                    method(actor_id, sunday, expected_revision=state["revision"])
                    await show_event_note_detail(callback.message, actor_id, sunday, "✅ Сохранено.")
                else:
                    raise ValueError("Неизвестное действие — откройте заметки заново.")
        except (ValueError, PermissionError) as exc:
            await _answer_callback(callback, f"❌ {exc}")
            return
        except sqlite3.Error:
            debug.exception("Не удалось открыть или изменить заметку события")
            await _answer_callback(callback, "❌ Ошибка базы данных. Попробуйте ещё раз.")
            return
        await _answer_callback(callback)

    async def show_personal_reminder_summary(
        message: Message,
        actor_id: int,
        service_id: str,
        back_callback_data: str,
        *,
        month: date | None = None,
        page: int = 0,
    ) -> None:
        registry = service_registry()
        service = service_by_id(registry, service_id) if registry else None
        if registry is None or service is None:
            await _send_dialog(message, "Служение не найдено.", parse_mode=None)
            return

        now = datetime.now(context.timezone)
        current = now.date().replace(day=1)
        following = date(*next_month(current.year, current.month), 1)
        month = month or current
        if month not in (current, following):
            raise ValueError("Доступны только текущий и следующий месяц.")
        pending = pending_inputs[actor_id]
        token = secrets.token_urlsafe(8)
        pending["step"] = "personal_summary"
        pending["personal_summary"] = {
            "token": token, "service_id": service_id,
            "back": back_callback_data,
        }
        try:
            entries = personal_reminder_forecast(
                registry, actor_id, service_id, month, now,
            )
        except (sqlite3.Error, OSError, RuntimeError, ValueError):
            debug.exception("Не удалось построить сводку личных напоминаний")
            entries = [
                "❌ Не удалось прочитать график и настройки уведомлений. "
                "Прогноз недоступен. Нажмите «Обновить» или вернитесь позже."
            ]
        pages = [""]
        for entry in entries:
            for chunk in _telegram_text_chunks(entry, 2800):
                combined = "\n\n".join(filter(None, (pages[-1], chunk)))
                if visible_units(combined) > 2800:
                    pages.append(chunk)
                else:
                    pages[-1] = combined
        page = min(max(page, 0), len(pages) - 1)

        def action(
            label: str, selected: date, number: int = 0,
        ) -> InlineKeyboardButton:
            return InlineKeyboardButton(
                text=label,
                callback_data=f"psum:{token}:{selected:%Y%m}:{number}",
            )

        rows = [[
            action("📅 Текущий месяц", current),
            action("📅 Следующий месяц", following),
        ]]
        paging = []
        if page:
            paging.append(action("⬅️ Предыдущее", month, page - 1))
        if page + 1 < len(pages):
            paging.append(action("➡️ Далее", month, page + 1))
        if paging:
            rows.append(paging)
        rows.append([action("🔄 Обновить", month, page)])
        rows.append([InlineKeyboardButton(
            text="⬅️ К напоминаниям", callback_data=back_callback_data,
        )])
        await _send_dialog(
            message,
            f"📊 {service_label(service)} › Напомнить › Сводка\n"
            f"{month_title(month.year, month.month)} · часовой пояс: {context.timezone}\n"
            f"Прогноз на {now:%d.%m.%Y %H:%M}, не гарантия доставки Telegram.\n\n"
            f"{pages[page]}\n\nСтраница {page + 1}/{len(pages)}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode=None,
            _dialog_text_limit=4000,
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=6,
        )

    @admin_router.callback_query(F.data.startswith("psum:"))
    async def on_personal_summary_page(callback: CallbackQuery) -> None:
        if (
            not callback.from_user or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback)
            return
        parts = callback.data.split(":")
        pending = pending_inputs.get(callback.from_user.id)
        state = pending.get("personal_summary") if pending else None
        if (
            len(parts) != 4 or state is None
            or pending.get("step") != "personal_summary"
            or state["token"] != parts[1]
        ):
            await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
            return
        try:
            if not is_service_admin(callback.from_user.id, state["service_id"]):
                raise PermissionError("Недостаточно прав.")
            month = datetime.strptime(parts[2], "%Y%m").date()
            page = int(parts[3])
            if page < 0:
                raise ValueError("Некорректная страница.")
            await show_personal_reminder_summary(
                callback.message, callback.from_user.id, state["service_id"],
                state["back"], month=month, page=page,
            )
        except (PermissionError, ValueError) as exc:
            await _answer_callback(callback, f"⚠️ {exc}")
            return
        except sqlite3.Error:
            debug.exception("Не удалось проверить права на сводку")
            await _answer_callback(callback, "❌ Не удалось проверить права.")
            return
        await _answer_callback(callback)

    async def show_service_reminder_choices(
        message: Message, actor_id: int, service_id: str,
    ) -> None:
        registry = service_registry()
        service = service_by_id(registry, service_id) if registry else None
        if registry is None or service is None:
            await _send_dialog(message, "Служение не найдено.", parse_mode=None)
            return
        tasks = registry.task_picker_rows(service_id)
        if not tasks:
            await ask_for_service_parameters(
                message,
                actor_id,
                "service_notify",
                service_id,
                service_label(service),
                notify_scoped=True,
                notify_no_tasks=True,
                open_reminders=True,
            )
            return

        session_id = secrets.token_urlsafe(9)
        pending_inputs[actor_id] = {
            "operation": "service_tasks",
            "service_id": service_id,
            "session_id": session_id,
            "step": "reminder_choice",
            "task_ids": {item["position"]: int(item["key"]) for item in tasks if "key" in item},
        }
        lines = [
            f"🔔 {service_label(service)} · напоминания",
            "",
            "ℹ️ Выберите общие напоминания или задачу.",
        ]
        if any(not task["enabled"] for task in tasks):
            lines += [
                "",
                "🔴 Выключенную задачу сначала включите через "
                "«📋 Задачи».",
            ]
        buttons = [
            InlineKeyboardButton(
                text="🔔 Общие",
                callback_data=(
                    f"svc_tasks:notify:{service_id}:s:{session_id}"
                ),
            )
        ]
        buttons.append(InlineKeyboardButton(
            text="📊 Сводка",
            callback_data=f"service:service_reminder_summary:{service_id}",
        ))
        if len(tasks) <= 3:
            buttons.extend(
                InlineKeyboardButton(
                    text=(
                        f"{'🟢' if task['enabled'] else '🔴'} "
                        f"{task_emoji(task['name'])} {task['name']}"
                    )[:60],
                    callback_data=(
                        f"svc_tasks:notify:{service_id}:"
                        f"{task['position']}:{session_id}"
                    ),
                )
                for task in tasks
            )
        else:
            buttons.append(InlineKeyboardButton(
                text="📋 Выбрать задачу",
                callback_data=(
                    f"svc_tasks:pick_notify:{service_id}:{session_id}"
                ),
            ))
        buttons.append(InlineKeyboardButton(
            text="⬅️ К карточке служения",
            callback_data=f"service:service_settings:{service_id}",
        ))
        await _send_dialog(
            message,
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=layout_buttons(buttons)
            ),
            _dialog_keyboard_limit=6,
            parse_mode=None,
        )

    async def show_service_reminder_tasks(
        message: Message, service_id: str, session_id: str,
    ) -> None:
        registry = service_registry()
        service = service_by_id(registry, service_id) if registry else None
        if service is None or registry is None:
            await _send_dialog(message, "Служение не найдено.", parse_mode=None)
            return
        tasks = registry.list_service_tasks(service_id) if registry else []
        buttons = [
            InlineKeyboardButton(
                text=(
                    f"{'🟢' if task['enabled'] else '🔴'} "
                    f"{task_emoji(task['name'])} {task['name']}"
                )[:60],
                callback_data=(
                    f"svc_tasks:pick_notify:{service_id}:"
                    f"{task['position']}:{session_id}"
                ),
            )
            for task in tasks
        ]
        buttons.append(InlineKeyboardButton(
            text="⬅️ К выбору напоминаний",
            callback_data=f"service:service_reminders:{service_id}",
        ))
        lines = [
            f"📋 {service_label(service)} · выберите задачу для напоминаний"
        ]
        if any(not task["enabled"] for task in tasks):
            lines += [
                "",
                "🔴 Выключенную задачу сначала включите через "
                "«📋 Задачи».",
            ]
        await _send_dialog(
            message,
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=layout_buttons(buttons)
            ),
            _dialog_keyboard_limit=6,
            parse_mode=None,
        )

    async def show_task_days(
        message: Message, service_id: str, session_id: str,
        notice: str | None = None,
    ) -> None:
        """«📅 Дни задач»: у задачи свой день недели (спевка — ср, вс −4).
        Тогда график показывается по неделям."""
        registry = service_registry()
        service = service_by_id(registry, service_id)
        tasks = [
            task for task in registry.list_service_tasks(service_id)
            if task["enabled"]
        ]
        lines = [
            f"📅 {service_label(service)} · дни задач",
            "",
            "ℹ️ Задача со своим днём выполняется в этот день недели "
            "воскресенья графика (спевка — ср, «вс −4»). Тогда график "
            "показывается по неделям: «Неделя 26.10–01.11», под ней дни и "
            "задачи. Без своего дня — дни служения раздела «📅 График».",
            "",
            *(
                f"{task_emoji(task['name'])} {task['name']} — "
                + (
                    member_day_label(task["day_offset"])
                    if task["day_offset"] is not None else "дни служения"
                )
                for task in tasks
            ),
        ]
        if notice:
            lines = [notice, ""] + lines
        buttons = [
            InlineKeyboardButton(
                text=f"📅 {task['name']}"[:60],
                callback_data=(
                    f"svc_tasks:dpick:{service_id}:{task['position']}:"
                    f"{session_id}"
                ),
            )
            for task in tasks
        ]
        rows = layout_buttons(buttons) if buttons else []
        rows.append([InlineKeyboardButton(
            text="⬅️ К задачам",
            callback_data=f"svc_tasks:open:{service_id}",
        )])
        await _send_dialog(
            message,
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            parse_mode=None,
        )

    async def show_task_week(
        message: Message, service_id: str, session_id: str,
        notice: str | None = None,
    ) -> None:
        """«🔗 В одну неделю»: отмеченные задачи один человек берёт вместе
        (звук в вс и спевка в ср) — у всех, у кого они есть; личная
        настройка в карточке человека главнее."""
        registry = service_registry()
        service = service_by_id(registry, service_id)
        tasks = [
            task for task in registry.list_service_tasks(service_id)
            if task["enabled"]
        ]
        lines = [
            f"🔗 {service_label(service)} · в одну неделю",
            "",
            "ℹ️ Отмеченные задачи один человек берёт вместе в одну неделю "
            "(звук в вс и спевка в ср) — у всех, у кого есть обе. Если "
            "вместе некем — по отдельности. Для одного человека — "
            "«🔗 В одну неделю» в его карточке («👥 Команда»).",
        ]
        if notice:
            lines = [notice, ""] + lines
        buttons = [
            InlineKeyboardButton(
                text=f"{'🔗' if task['same_week'] else '⬜'} {task['name']}"[:60],
                callback_data=(
                    f"svc_tasks:wtog:{service_id}:{task['position']}:"
                    f"{session_id}"
                ),
            )
            for task in tasks
        ]
        rows = layout_buttons(buttons) if buttons else []
        rows.append([InlineKeyboardButton(
            text="⬅️ К задачам",
            callback_data=f"svc_tasks:open:{service_id}",
        )])
        await _send_dialog(
            message,
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            parse_mode=None,
        )

    def people_label(task: dict) -> str:
        # Задача служения (people_needed / people_max) или задача графика
        # (registry.plan_tasks: needed / max).
        low = task.get("needed", task.get("people_needed"))
        high = task.get("max", task.get("people_max"))
        return str(low) if high == low else f"{low}–{high}"

    PEOPLE_CHOICES = (
        (1, 1), (2, 2), (3, 3), (4, 4), (5, 5),
        (1, 2), (2, 3), (3, 4), (4, 5),
    )

    async def show_task_people(
        message: Message, service_id: str, back: str = "o",
        notice: str | None = None,
    ) -> None:
        """«👥 Нужно людей»: сколько человек ставить в задачу на одно
        воскресенье при распределении графика по опросу (этап 5) — число
        или диапазон «минимум–максимум». back: «o» — к опросу, «t» — к
        задачам служения."""
        registry = service_registry()
        service = service_by_id(registry, service_id) if registry else None
        if service is None:
            await _send_dialog(message, "Служение не найдено.", parse_mode=None)
            return
        # Служение без задач — одна строка с его названием.
        tasks = sort_tasks_for_display(
            registry.plan_tasks(service_id), service_id, name=lambda task: task["name"],
        )
        lines = [
            f"👥 {service_label(service)} · нужно людей",
            "",
            "ℹ️ Сколько человек бот ставит в задачу на одно воскресенье при "
            "составлении графика. Диапазон «3–4»: минимум обязателен (иначе "
            "⚠️), сверх него — если есть кем.",
            "",
            *(
                f"{task_emoji(task['name'])} {task['name']} — "
                f"{people_label(task)}"
                for task in tasks
            ),
            "",
            "⚖️ Приоритет: "
            + readiness.ALLOCATION_PRIORITY_LABELS[
                registry.get_readiness_settings(service_id)[
                    "allocation_priority"
                ]
            ],
        ]
        if notice:
            lines = [notice, ""] + lines
        buttons = [
            readiness_button(
                f"👥 {task['name']} · {people_label(task)}"[:60],
                "ppick", service_id, f"{task['position']}.{back}",
            )
            for task in tasks
        ]
        rows = layout_buttons(buttons) if buttons else []
        rows.append([readiness_button(
            "⚖️ Приоритет распределения", "alloc", service_id, back,
        )])
        rows.append([
            readiness_button("⬅️ К опросу", "open", service_id)
            if back == "o" else InlineKeyboardButton(
                text="⬅️ К задачам",
                callback_data=f"svc_tasks:open:{service_id}",
            )
        ])
        await _send_dialog(
            message,
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            _dialog_keep_rows=True,
            parse_mode=None,
        )

    async def show_allocation_priority(
        message: Message, service_id: str, back: str = "o",
    ) -> None:
        registry = service_registry()
        service = service_by_id(registry, service_id) if registry else None
        if service is None:
            await _send_dialog(message, "Служение не найдено.", parse_mode=None)
            return
        settings = registry.get_readiness_settings(service_id)
        choices = (
            (
                readiness.ALLOCATION_MINIMUM_LOAD,
                "Меньше участий у каждого",
                "Учитывать всю команду, включая тех, кто не ответил. "
                "Это помогает распределять служения по месяцу равномернее.",
            ),
            (
                readiness.ALLOCATION_RESPONDENTS_FIRST,
                "Сначала ответившие",
                "Сначала равномерно распределять ответивших. Не ответивших "
                "подключать как резерв, когда без них не закрыть обязательные "
                "места.",
            ),
        )
        rows = [
            [readiness_button(
                f"{'✅ ' if value == settings['allocation_priority'] else '⚖️ '}"
                f"{label}",
                "allocset", service_id, f"{value}.{back}",
            )]
            for value, label, _ in choices
        ]
        rows.append([readiness_button(
            "⬅️ К людям", "people", service_id, back,
        )])
        await _send_dialog(
            message,
            f"⚖️ {service_label(service)} · приоритет распределения\n\n"
            + "\n\n".join(
                f"{value}. {label}\n{description}"
                for value, label, description in choices
            )
            + "\n\nНастройка сразу влияет на предварительный график открытого "
            "опроса, не меняя ответы. График «Авто» всегда распределяет "
            "участия по всей команде.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            parse_mode=None,
        )

    async def show_task_people_choice(
        message: Message, service_id: str, task: dict, back: str
    ) -> None:
        current = (task["needed"], task["max"])
        buttons = [
            readiness_button(
                f"{'✅' if (low, high) == current else '👥'} "
                + (str(low) if low == high else f"{low}–{high}"),
                "pset", service_id, f"{task['position']}.{low}.{high}.{back}",
            )
            for low, high in PEOPLE_CHOICES
        ]
        rows = [buttons[index:index + 3] for index in range(0, len(buttons), 3)]
        rows.append([readiness_button(
            "⬅️ К списку", "people", service_id, back
        )])
        await _send_dialog(
            message,
            f"👥 {task_emoji(task['name'])} {task['name']}\n\n"
            f"Сейчас: {people_label(task)}. Сколько человек нужно на одно "
            "воскресенье? Диапазон — минимум и максимум.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            parse_mode=None,
        )

    # Окно дней служения от воскресенья (Уборка — сб–пн).
    DAY_WINDOWS = {
        (0, 0): "только вс", (-1, 0): "сб–вс", (0, 1): "вс–пн",
        (-1, 1): "сб–пн", (-2, 0): "пт–вс", (-2, 1): "пт–пн",
        (-3, 1): "чт–пн",
    }
    READINESS_TIMES = ("09:00", "10:00", "12:00", "18:00", "19:00", "20:00")
    READINESS_DEADLINES = ("12:00", "18:00", "20:00", "21:00", "22:00", "23:00")

    def readiness_button(text: str, action: str, service_id: str,
                         arg: str | None = None) -> InlineKeyboardButton:
        data = f"rdy:{action}:{service_id}" + (f":{arg}" if arg else "")
        return InlineKeyboardButton(text=text, callback_data=data)

    schedule_send_formats = {"text": "Текст", "png": "Картинка"}
    schedule_send_actions = {"text": "Текстом", "png": "Картинкой"}
    publication_policy_options = {
        "update": ("Обновление", {
            "edit": "Редактировать сообщение",
            "new": "Отправить новое и удалить старое",
        }),
        "switch": ("При смене вида", {"replace": "Заменить", "add": "Добавить"}),
    }

    def publication_button(text, action, service_id, arg):
        return InlineKeyboardButton(text=text, callback_data=f"spub:{action}:{service_id}:{arg}")

    async def render_publication_png(registry, plan, *, working=False):
        try:
            return await asyncio.to_thread(
                schedule_plan.plan_png, registry, plan, working=working,
                schedule_source_key=getattr(context, "schedule_source_key", None),
            )
        except Exception as exc:
            raise ValueError("Не удалось подготовить PNG. Повторите попытку или выберите текст.") from exc

    def publication_document(service_id, month, data):
        return BufferedInputFile(data, filename=f"{service_id}-{month}.png")

    async def show_month_graph(
        message: Message, actor_id: int, service_id: str, page: int = 0,
        *, summary: bool = False, month: date | None = None, notice: str | None = None,
    ) -> None:
        registry = service_registry()
        service = registry.get_service(service_id)
        current_month = datetime.now(context.timezone).date().replace(day=1)
        month = month or current_month
        month_key = month.strftime("%Y%m")
        request = {
            "operation": "graph_summary" if summary else "graph_view",
            "service_id": service_id, "month": month_key,
        }
        pending_inputs[actor_id] = request
        try:
            text = await asyncio.to_thread(
                schedule_plan.month_overview, registry, actor_id, service_id, month,
                include_load=summary,
            )
        except (sqlite3.Error, OSError, RuntimeError, ValueError):
            debug.exception("Не удалось прочитать месячный график")
            text = (
                "❌ Не удалось прочитать сохранённый график. "
                "Вернитесь к служению и откройте «График» повторно."
            )
        if pending_inputs.get(actor_id) is not request or not is_service_admin(actor_id, service_id):
            if notice:
                await message.answer(notice, parse_mode=None)
            return
        chunks = screen_text_chunks(text, 2800)
        page = min(max(page, 0), len(chunks) - 1)
        rows = [[
            readiness_button("✏️ Изменить", "pedit", service_id, month.strftime("%Y%m")),
            readiness_button("🔁 Замены", "repl", service_id),
            InlineKeyboardButton(text="🖼 картинка", callback_data=f"gpng:{service_id}:{month_key}"),
        ], [
            readiness_button("🗳 Опрос", "open", service_id),
            readiness_button("🧮 Авто", "pfree", service_id, month_key),
            InlineKeyboardButton(
                text="📥 Yandex",
                callback_data=f"xls:graph:{service_id}:{month_key}",
            ),
            text_button("📝 Тексты", "texts", service_id, origin=f"{month_key}.{page}"),
        ], [
            readiness_button("📊 Сводка", "summary", service_id, month_key),
            publication_button("📤 Отправить", "months", service_id, month_key),
            publication_button("⚙️ Вид", "settings", service_id, month_key),
        ]]
        if not summary:
            web_rows = editor_rows(message, service_id, month.strftime("%Y-%m"), team=True)
            if web_rows:
                _, creation, publication = rows
                rows = [*web_rows, creation[:3], [publication[1]]]
        paging = []
        action = "summary" if summary else "month"
        month_names = (
            "Янв", "Февр", "Март", "Апр", "Май", "Июнь",
            "Июль", "Авг", "Сент", "Окт", "Нояб", "Дек",
        )
        choices = []
        for year, number in graph_months(current_month):
            target = date(year, number, 1)
            label = f"{month_names[number - 1]} {year}"
            if target == month:
                label = f"✓ {label}"
            elif target < month:
                label = f"← {label}"
            else:
                label = f"{label} →"
            choices.append(readiness_button(label, action, service_id, f"{target:%Y%m}.0"))
        rows = [choices] if summary else [choices, *rows]

        def page_arg(number):
            return f"{month:%Y%m}.{number}"

        if page:
            paging.append(readiness_button(
                "⬅️ Предыдущее", action, service_id, page_arg(page - 1),
            ))
        if page + 1 < len(chunks):
            paging.append(readiness_button(
                "➡️ Далее", action, service_id, page_arg(page + 1),
            ))
        if paging:
            rows.append(paging)
        if summary:
            rows += [
                [readiness_button("🔄 Обновить", "summary", service_id, page_arg(page))],
                [readiness_button("⬅️ К графику", "month", service_id, f"{month_key}.0")],
            ]
        else:
            rows.append([
                InlineKeyboardButton(
                    text="⬅️ К служению",
                    callback_data=f"service:service_settings:{service_id}",
                ),
                readiness_button("❓ Справка", "graphhelp", service_id, page_arg(page)),
            ])
        await _send_dialog(
            message,
            f"📅 {service_label(service)} › График"
            + (" › Сводка" if summary else "") + "\n"
            f"{month_title(month.year, month.month)}\n\n"
            + (f"{notice}\n\n" if notice else "") + chunks[page]
            + (f"\n\nСтраница {page + 1}/{len(chunks)}" if len(chunks) > 1 else ""),
            _dialog_guard=lambda: pending_inputs.get(actor_id) is request and is_service_admin(actor_id, service_id),
            _dialog_fallback=notice,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode=None, _dialog_text_limit=4000,
            _dialog_keyboard_limit=max(6, sum(len(row) for row in rows)),
            _dialog_keep_rows=True, _dialog_add_button_icons=False,
            _dialog_max_columns=3 if summary else 4,
        )

    @admin_router.callback_query(F.data.startswith("gpng:"))
    async def on_graph_png(callback: CallbackQuery) -> None:
        message = callback.message
        if not callback.from_user or not message or message.chat.type != ChatType.PRIVATE:
            await _answer_callback(callback)
            return
        _, _, data = callback.data.partition(":")
        service_id, _, month_key = data.partition(":")
        actor_id = callback.from_user.id
        screen_id = message.message_id
        screen_key = (actor_id, screen_id)
        request = pending_inputs.get(actor_id)

        def owns_graph() -> bool:
            return (
                pending_inputs.get(actor_id) is request
                and (nav_state.get(actor_id) or {}).get("screen") == screen_id
            )

        if not request or not (
            request.get("operation") == "graph_view" and request.get("service_id") == service_id
            and request.get("month") == month_key and request.get("menu_message_id") == screen_id
            and owns_graph()
        ):
            await _answer_callback(callback, "⚠️ Экран устарел — откройте график заново.")
            return
        if not is_service_admin(actor_id, service_id):
            await _answer_callback(callback, "❌ Недостаточно прав.")
            return
        if actor_id in graph_png_uploads or request.get("png_message_id") is not None:
            await _answer_callback(callback, "ℹ️ Картинка уже запрошена.")
            return

        graph_png_uploads.add(actor_id)
        unattached_file_id = None
        try:
            await _answer_callback(callback, "⏳ Готовлю картинку…")
            if not owns_graph():
                return
            previous_attachment = graph_png_files.get(actor_id)
            if previous_attachment is not None:
                cleanup_id, uploaded_at = previous_attachment
                if not await delete_graph_png(actor_id, cleanup_id):
                    if not owns_graph():
                        return
                    if graph_png_files.get(actor_id) == previous_attachment:
                        if monotonic() - uploaded_at < 48 * 60 * 60:
                            await message.answer(
                                "⚠️ Предыдущая картинка ещё в чате. Удалите её вручную или повторите попытку.",
                                parse_mode=None,
                            )
                            return
                        await message.answer(
                            "⚠️ Telegram не удалил старую картинку. При необходимости удалите её вручную.",
                            parse_mode=None,
                        )
                        if graph_png_files.get(actor_id) == previous_attachment:
                            graph_png_files.pop(actor_id)
                if not owns_graph():
                    return
            month = date(int(month_key[:4]), int(month_key[4:]), 1)
            data = await asyncio.to_thread(
                schedule_plan.month_png, service_registry(), service_id, month,
                schedule_source_key=getattr(context, "schedule_source_key", None),
            )
            if not owns_graph() or not is_service_admin(actor_id, service_id):
                return
            if data is None:
                await message.answer("ℹ️ На этот месяц пока нет сохранённого графика.", parse_mode=None)
                return
            screen_parts.setdefault(screen_key, (screen_id,))
            attachment = await context.bot.send_document(
                actor_id, publication_document(service_id, f"{month:%Y-%m}", data),
            )
            unattached_file_id = attachment.message_id
            graph_png_files[actor_id] = (unattached_file_id, monotonic())
            if screen_key in screen_parts and owns_graph() and is_service_admin(actor_id, service_id):
                parts = (*take_screen_parts(actor_id, screen_id), unattached_file_id)
                for part in parts:
                    screen_parts[(actor_id, part)] = parts
                request["png_message_id"] = unattached_file_id
                unattached_file_id = None
        except (TelegramAPIError, sqlite3.Error, OSError, RuntimeError, ValueError):
            debug.exception("Не удалось открыть PNG месячного графика")
            if owns_graph():
                await message.answer("❌ Не удалось открыть картинку. Повторите попытку.", parse_mode=None)
        finally:
            try:
                if unattached_file_id is not None:
                    await delete_graph_png(actor_id, unattached_file_id)
            finally:
                graph_png_uploads.discard(actor_id)

    def publication_retry_notice(registry, service, month):
        service_id, chat_id = service["id"], service.get("max_chat_id")
        lines = []
        if chat_id and registry.max_schedule_delivery_failed(service_id, month, chat_id):
            previous = registry.max_schedule_publication(service_id, month)
            if previous and previous["queued"]:
                lines.append("При повторе без изменений MAX получит сообщение из очереди с исходным заголовком.")
        lines.append("Если изменить текст, график или формат, это будет новая отправка.")
        return "\n".join(lines)

    def publication_settings_rows(service, month_with_origin, mode, back):
        service_id = service["id"]
        formats = schedule_plan.PUBLICATION_FORMATS
        show_changes = service.get("schedule_publication_show_changes", True)
        rows = [[
            publication_button(
                ("✅ " if choice == mode else "") + label,
                "set", service_id, f"{month_with_origin}.{choice}",
            )
            for choice, label in schedule_send_formats.items() if choice in formats
        ]]
        rows.append([publication_button(
            f"Показать изменения · {'да' if show_changes else 'нет'}",
            "changes", service_id, f"{month_with_origin}.{int(not show_changes)}",
        )])
        for setting, (title, options) in publication_policy_options.items():
            selected = service.get(f"schedule_publication_{setting}", next(iter(options)))
            rows.append([publication_button(
                f"{title} · {options[selected]}", "policy", service_id,
                f"{month_with_origin}.{setting}",
            )])
        rows.append([back, publication_button(
            "❓ Справка", "help", service_id, f"{month_with_origin}.settings",
        )])
        return rows

    async def show_publication_composer(
        message, actor_id, service, month, extra="", *, edit=None, version=None, state=None,
        retry_mode=None, notice=None,
    ):
        registry = service_registry()
        sid = service["id"]
        key = month.strftime("%Y%m")
        plan = registry.get_schedule_plan(sid, month.strftime("%Y-%m"))
        if version and version != plan_version(plan)[:12]:
            raise ValueError("График изменился. Откройте «Отправить» заново.")
        update = schedule_plan.publication_is_update(registry, service, plan)
        settings = registry.get_readiness_settings(sid)
        kind = "pubupd" if update else "pub"
        template = settings.get(READINESS_TEXTS[kind][0])
        title = schedule_plan.publication_title(
            service, month.strftime("%Y-%m"), update, {**settings, "plan_common_template": ""},
        )
        common = schedule_plan.common_message(service, month.strftime("%Y-%m"), settings)
        if state is None:
            state = {}
        state.update({
            "operation": "schedule_compose", "service_id": sid, "month": key, "extra": extra,
            "retry_mode": retry_mode,
            "edit": edit, "kind": kind, "template": template, "token": secrets.token_hex(4),
        })
        pending_inputs[actor_id] = state
        heading = f"📤 {service_label(service)} › График › {month_title(month.year, month.month)} › Отправить"
        if edit:
            if edit == "title":
                default = readiness.DEFAULT_PLAN_UPDATE_TITLE if update else readiness.DEFAULT_PLAN_TITLE
                label = "обновления" if update else "первой публикации"
                body = (f"✏️ Шаблон заголовка {label} для этого служения\n\n{template or default}\n\n"
                        "Введите новый шаблон. Поля — {service_name} и {month}. "
                        "Изменение сохранится для следующих публикаций.")
            else:
                body = ("Введите абзац после общего сообщения только для этой отправки (до 800 символов)."
                        + (f"\n\n{extra}" if extra else ""))
            rows = [[publication_button("⬅️ Назад", "months", sid, key)]]
        else:
            mode = schedule_send_formats.get(retry_mode or service.get("schedule_publication_format"), "Текст")
            body = (f"Формат отправки — {mode.lower()}.\nЗаголовок — {title}\n"
                    f"Общее сообщение — {common or 'не задано'}\n"
                    f"Свой текст — {extra or 'не добавлен'}")
            if retry_mode:
                body += "\n\n" + publication_retry_notice(registry, service, month.strftime("%Y-%m"))
            if not plan or not plan.get("approved"):
                body += "\n\n⚠️ Утверждённого графика за этот месяц нет. Сначала утвердите график."
            arg = f"{key}.{state['token']}"
            rows = [
                [publication_button("👁 Предпросмотр", "open", sid, arg)],
                [publication_button("✏️ Шаблон заголовка", "title", sid, arg),
                 publication_button("✏️ Свой текст" if extra else "➕ Свой текст", "note", sid, arg)],
            ]
            if extra:
                rows.append([publication_button("🗑 Удалить свой текст", "clear", sid, arg)])
            rows += [
                [publication_button("⚙️ Вид отправки", "settings", sid, f"{key}-send")],
                [readiness_button("⬅️ К графику", "month", sid, f"{key}.0"),
                 publication_button("❓ Справка", "help", sid, f"{key}.months")],
            ]
        await _send_dialog(
            message, f"{heading}\n\n" + (f"{notice}\n\n" if notice else "") + body, parse_mode=None,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_guard=lambda: pending_inputs.get(actor_id) is state and is_service_admin(actor_id, sid),
            _dialog_fallback=notice,
            _dialog_keep_rows=True, _dialog_add_button_icons=False, _dialog_keyboard_limit=7,
            _dialog_text_limit=4000,
        )

    async def show_schedule_publication_preview(
        message, actor_id: int, pending: dict, page: int, *, owns_screen, png: bytes | None = None,
    ) -> None:
        service_id, token = pending["service_id"], pending["token"]
        body = (pending["text"] if pending["show_text"]
                else pending["png_title"] + "\n\nГрафик будет отправлен картинкой.")
        if pending.get("update_notice"):
            body += "\n\nТекстовое уведомление об изменениях\n\n" + pending["update_notice"]
        chunks = screen_text_chunks(body, 3000)
        if not 0 <= page < len(chunks):
            raise ValueError("Страница больше не доступна. Откройте предпросмотр заново.")
        rows = []
        paging = [
            InlineKeyboardButton(text=label, callback_data=f"spub:page:{service_id}:{token}.{index}")
            for index, label in ((page - 1, "⬅️ Предыдущее"), (page + 1, "➡️ Далее"))
            if 0 <= index < len(chunks)
        ]
        if paging:
            rows.append(paging)
        send_label = "🔄 Обновить в чате" if pending["update"] else "📤 Отправить"
        rows.extend([
            [InlineKeyboardButton(
                text="📤 Подтвердить отправку" if pending.get("retry") else send_label,
                callback_data=f"spub:send:{service_id}:{token}",
            )],
            [readiness_button(
                "⬅️ К графику", "month", service_id,
                f"{pending['month'].replace('-', '')}.0",
            )],
        ])
        text = f"{pending['header']}\n\n{chunks[page]}"
        if len(chunks) > 1:
            text += f"\n\nСтраница {page + 1}/{len(chunks)}"
        await _send_dialog(
            message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_guard=owns_screen,
            _dialog_document=publication_document(service_id, pending["month"], png) if png else None,
            _dialog_keep_rows=True, _dialog_text_limit=4000,
        )

    async def open_approved_preview(
        message, actor_id, service, month, mode, pending, owns_screen, *, extra="", retry=False,
    ):
        registry = service_registry()
        service_id = service["id"]
        publication_month = month.strftime("%Y-%m")
        show_changes = service.get("schedule_publication_show_changes", True)

        def publication_preview_is_current():
            return owns_screen() and is_service_admin(actor_id, service_id)

        plan = registry.get_schedule_plan(service_id, publication_month)
        text = schedule_plan.approved_publication_preview(registry, service, plan, extra_text=extra)
        modes = schedule_plan.publication_modes(service, plan, mode, approved_only=True)
        update = schedule_plan.publication_edit_source(service, plan, mode) is not None
        pending.update({
            "operation": "schedule_publication", "service_id": service_id, "extra": extra,
            "token": secrets.token_hex(4), "month": publication_month, "text": text,
            "version": plan_version(plan), "update": update,
            "mode": mode, "policy": schedule_plan.publication_policy(service), "retry": retry,
            "show_text": "text" in modes,
            "target": (service.get("group_chat_id"), service.get("group_thread_id"), service.get("max_chat_id")),
        })
        if show_changes and all(schedule_plan.publication_edit_source(service, plan, item)
                                for item in modes):
            pending["update_notice"] = schedule_plan.approved_update_notice(registry, service, plan)
        png = None
        if "png" in modes:
            pending["png_title"] = schedule_plan.publication_title(
                service, publication_month, schedule_plan.publication_is_update(registry, service, plan),
                registry.get_readiness_settings(service_id), extra_text=extra,
            )
            png = await render_publication_png(registry, plan)
            pending["png_digest"] = hashlib.sha256(png).digest()
        title = await group_chat_title(service.get("group_chat_id"))
        if not publication_preview_is_current():
            return
        publication_action = (
            publication_retry_notice(registry, service, publication_month) if retry
            else schedule_plan.publication_preview_action(service, plan, modes)
        )
        targets = publication_targets(service, title)
        heading = f"{service_label(service)} › График"
        pending["header"] = (
            f"📤 {heading} › Отправить › {month_title(month.year, month.month)}"
            f"\n\n{targets}"
            + (f"\n{publication_action}" if publication_action else "")
        )
        if (service.get("group_chat_id") and "png_title" in pending
                and len(screen_text_chunks(plain_text(pending["png_title"]), 1024)) > 1):
            pending["header"] += "\nℹ️ В Telegram часть подписи придёт отдельным сообщением после картинки."
        await show_schedule_publication_preview(
            message, actor_id, pending, 0, owns_screen=publication_preview_is_current, png=png,
        )

    @admin_router.callback_query(F.data.startswith("spub:"))
    async def on_schedule_publication(callback: CallbackQuery) -> None:
        message = callback.message
        if not callback.from_user or not message or message.chat.type != ChatType.PRIVATE:
            await _answer_callback(callback)
            return
        parts = callback.data.split(":")
        if len(parts) != 4:
            await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
            return
        _, action, service_id, arg = parts
        actor_id = callback.from_user.id
        registry = service_registry()
        if registry is None or not is_service_admin(actor_id, service_id):
            await _answer_callback(callback, "❌ Недостаточно прав.")
            return
        pending = pending_inputs.get(actor_id)
        publication_screen = (nav_state.get(actor_id) or {}).get("screen")

        def publication_screen_is_current() -> bool:
            return (nav_state.get(actor_id) or {}).get("screen") == publication_screen

        def publication_preview_is_current() -> bool:
            return (pending_inputs.get(actor_id) is pending and publication_screen_is_current()
                    and (action == "send" or is_service_admin(actor_id, service_id)))

        async def clear_publication_screen() -> bool:
            nonlocal pending
            if not await clean_and_clear_pending_actor(actor_id, owns_screen=publication_preview_is_current):
                return False
            pending = None
            await clean_previous_menu(message, debug)
            return publication_preview_is_current()

        source_id = getattr(message, "message_id", None)
        if action == "review" and source_id is not None and source_id != publication_screen:
            await _answer_callback(callback, "⚠️ Откройте график заново.")
            return
        if action in {"set", "changes", "policy", "policyset"} and source_id is not None and source_id != publication_screen:
            await _answer_callback(callback, "⚠️ Откройте настройки отправки заново.")
            return
        if action in {"page", "send"} and source_id is not None and source_id != publication_screen:
            await _answer_callback(callback, "⚠️ Откройте предпросмотр заново.")
            return

        publication_month = None
        result = None
        try:
            if action in {
                "months", "settings", "set", "changes", "policy", "policyset", "help",
                "open", "review", "title", "note", "clear", *schedule_send_formats,
            }:
                month_with_origin, _, mode_arg = arg.partition(".")
                from_month_picker = month_with_origin.endswith("-send")
                month_arg = month_with_origin.removesuffix("-send")
                month = graph_month(month_arg)
                if month is None:
                    await _answer_callback(
                        callback, "⚠️ Выберите один из трёх доступных месяцев в разделе «График».",
                    )
                    return
                publication_month = month.strftime("%Y-%m")
                service = registry.get_service(service_id)
                if service is None:
                    raise ValueError("Служение больше не существует.")
                if action == "review" and mode_arg != plan_version(
                    registry.get_schedule_plan(service_id, publication_month)
                )[:12]:
                    await _answer_callback(callback, "⚠️ График изменился. Откройте «Отправить» заново.")
                    return
                compose = pending if (
                    pending and pending.get("operation") == "schedule_compose"
                    and pending.get("service_id") == service_id and pending.get("month") == month_arg
                ) else None
                if action in {"title", "note", "clear"} or (action == "open" and mode_arg):
                    if (not compose or mode_arg != compose["token"] or compose.get("edit")
                            or (source_id is not None and source_id != publication_screen)):
                        await _answer_callback(callback, "⚠️ Откройте отправку заново.")
                        return
                resume = compose and (action in {"months", "title", "note", "clear"}
                                      or action == "open" and mode_arg)
                extra = compose["extra"] if resume and action != "clear" else ""
                retry_mode = compose.get("retry_mode") if resume else None
                back = readiness_button("⬅️ Назад", "month", service_id, f"{month_arg}.0")
                if from_month_picker:
                    back = publication_button("⬅️ Назад", "months", service_id, month_arg)
                formats = schedule_plan.PUBLICATION_FORMATS
                heading = f"{service_label(service)} › График"
                if action in {"settings", "set", "changes", "policy", "policyset"}:
                    async with dialog_locks.setdefault(actor_id, asyncio.Lock()):
                        if not publication_preview_is_current():
                            await _answer_callback(callback, "⚠️ Откройте настройки отправки заново.")
                            return
                        if not is_service_admin(actor_id, service_id):
                            raise PermissionError("Недостаточно прав.")
                        if action == "set":
                            if mode_arg not in schedule_plan.PUBLICATION_FORMATS:
                                raise ValueError("Этот формат недоступен для текущего чата.")
                            registry.set_schedule_publication_format(actor_id, service_id, mode_arg)
                        elif action == "changes":
                            if mode_arg not in {"0", "1"}:
                                raise ValueError("Выберите, показывать ли изменения.")
                            show_changes = mode_arg == "1"
                            registry.set_schedule_publication_show_changes(actor_id, service_id, show_changes)
                        elif action == "policyset":
                            setting, _, value = mode_arg.partition(".")
                            registry.set_schedule_publication_policy(actor_id, service_id, setting, value)
                        if not await clear_publication_screen():
                            await _answer_callback(callback, "⚠️ Откройте настройки отправки заново.")
                            return
                        if compose and from_month_picker:
                            if action == "set" and compose.get("retry_mode"):
                                compose["retry_mode"] = mode_arg
                            retry_mode = compose.get("retry_mode")
                            pending = compose
                            pending_inputs[actor_id] = compose
                        service = registry.get_service(service_id)
                        if service is None:
                            raise ValueError("Служение больше не существует.")
                        mode = retry_mode or service.get("schedule_publication_format", "text")
                        if mode not in formats:
                            mode = formats[0]
                        if action == "policy":
                            if mode_arg not in publication_policy_options:
                                raise ValueError("Раздел настроек больше не доступен.")
                            title, options = publication_policy_options[mode_arg]
                            selected = service.get(f"schedule_publication_{mode_arg}", next(iter(options)))
                            rows = [[publication_button(
                                ("✅ " if value == selected else "") + label, "policyset", service_id,
                                f"{month_with_origin}.{mode_arg}.{value}",
                            )] for value, label in options.items()]
                            rows.append([publication_button(
                                "⬅️ Назад", "settings", service_id, month_with_origin,
                            )])
                            await _send_dialog_locked(
                                message, f"⚙️ {heading} › Вид отправки › {title}",
                                reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                                _dialog_keep_rows=True, _dialog_add_button_icons=False,
                                _dialog_guard=publication_preview_is_current,
                            )
                            await _answer_callback(callback)
                            return
                        rows = publication_settings_rows(service, month_with_origin, mode, back)
                        await _send_dialog_locked(
                            message, f"⚙️ {heading} › Вид отправки\n\n"
                            "Выберите формат и способ обновления.",
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                            _dialog_keep_rows=True, _dialog_add_button_icons=False,
                            _dialog_guard=publication_preview_is_current,
                            _dialog_keyboard_limit=7,
                        )
                        await _answer_callback(callback)
                        return
                mode = retry_mode or service.get("schedule_publication_format", "text")
                if mode not in formats:
                    mode = formats[0]
                if not await clear_publication_screen():
                    await _answer_callback(callback, "⚠️ Откройте график заново.")
                    return
                if action in {"months", "review", "title", "note", "clear"}:
                    await show_publication_composer(
                        message, actor_id, service, month, extra,
                        edit=action if action in {"title", "note"} else None,
                        version=mode_arg if action == "review" else None, retry_mode=retry_mode,
                    )
                    await _answer_callback(callback)
                    return
                if action == "help":
                    if compose:
                        pending = compose
                        pending_inputs[actor_id] = compose
                    help_pages = {
                        "months": (
                            "Отправить",
                            "Проверьте утверждённый график выбранного месяца в предпросмотре. "
                            "Шаблон заголовка и общее сообщение сохраняются для служения. "
                            "Свой текст добавляется только к этой отправке. "
                            "Изменить формат можно кнопкой «Вид отправки». "
                            "Если прошлое сообщение удалили, бот опубликует график заново.",
                        ),
                        "settings": (
                            "Вид отправки",
                            "Выберите текст или картинку. При «Показать изменения · нет» "
                            "бот отправит график с обычным заголовком и без списка изменений.\n\n"
                            "«Обновление» определяет, редактировать ли прежнее сообщение. "
                            "«При смене вида» позволяет заменить формат или оставить оба.",
                        ),
                    }
                    if mode_arg not in help_pages:
                        raise ValueError("Раздел справки больше не доступен.")
                    title, body = help_pages[mode_arg]
                    await _send_dialog(
                        message, f"❓ {heading} › {title} › Справка\n\n{body}",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            publication_button("⬅️ Назад", mode_arg, service_id, month_with_origin),
                        ]]),
                        _dialog_guard=publication_preview_is_current,
                    )
                    await _answer_callback(callback)
                    return
                if not publication_screen_is_current() or not is_service_admin(actor_id, service_id):
                    await _answer_callback(callback, "⚠️ Откройте график заново.")
                    return
                if action in formats:
                    mode = action
                if mode not in formats:
                    mode = formats[0]
                pending = {}
                pending_inputs[actor_id] = pending
                await open_approved_preview(
                    message, actor_id, service, month, mode, pending, publication_preview_is_current,
                    extra=extra, retry=bool(retry_mode),
                )
            elif (action in {"page", "send"} and pending
                  and pending.get("operation") == "schedule_publication"
                  and pending.get("service_id") == service_id
                  and arg.split(".", 1)[0] == pending.get("token")):
                publication_month = pending["month"]
                if action == "page":
                    raw_page = arg.partition(".")[2]
                    if not raw_page.isdecimal():
                        raise ValueError("Откройте предпросмотр заново.")
                    await clean_previous_menu(message, debug)

                    def can_read_page():
                        return publication_preview_is_current() and is_service_admin(actor_id, service_id)

                    if can_read_page():
                        await show_schedule_publication_preview(
                            message, actor_id, pending, int(raw_page),
                            owns_screen=can_read_page,
                        )
                else:
                    await _answer_callback(callback)
                    if arg != pending["token"]:
                        raise ValueError("Откройте предпросмотр заново.")
                    async with readiness.service_lock(service_id):
                        if not publication_preview_is_current():
                            return
                        if not is_service_admin(actor_id, service_id):
                            raise PermissionError("Недостаточно прав.")
                        service = registry.get_service(service_id)
                        plan = registry.get_schedule_plan(service_id, pending["month"])
                        if (service is None or plan_version(plan) != pending["version"]
                                or (service.get("group_chat_id"), service.get("group_thread_id"), service.get("max_chat_id"))
                                != pending["target"]):
                            raise ValueError("График или чат изменился. Откройте предпросмотр заново.")
                        if schedule_plan.publication_policy(service) != pending["policy"]:
                            raise ValueError("Настройки изменились. Откройте предпросмотр заново.")
                        png = None
                        if "png_digest" in pending:
                            png = await render_publication_png(registry, plan)
                            if not publication_preview_is_current():
                                return
                            png_changed = (
                                png is not None
                                and hashlib.sha256(png).digest() != pending["png_digest"]
                            )
                            current_plan = registry.get_schedule_plan(service_id, pending["month"])
                            if png_changed or plan_version(current_plan) != pending["version"]:
                                raise ValueError("График изменился. Откройте предпросмотр заново.")
                            if registry.get_service(service_id) != service:
                                raise ValueError("Настройки изменились. Откройте предпросмотр заново.")
                            if not is_service_admin(actor_id, service_id):
                                raise PermissionError("Недостаточно прав.")
                        pending_inputs.pop(actor_id, None)
                        result = await schedule_plan.publish(
                            context.bot, registry, service, plan, actor_id, debug,
                            TELEGRAM_TEXT_LIMIT, approved_only=True, expected_text=pending["text"],
                            png_data=png, expected_png_title=pending.get("png_title"),
                            mode=pending["mode"], expected_notice=pending.get("update_notice"),
                            extra_text=pending.get("extra", ""),
                        )
            else:
                await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                return
        except (PermissionError, ValueError) as exc:
            notice = f"⚠️ {exc}"
        except schedule_plan.PublishedNotSaved as exc:
            debug.exception("Сведения о публикации графика не сохранены")
            notice = ("⚠️ Не удалось убрать части неутверждённого графика. Сообщите суперадмину."
                      if exc.cleanup_pending else
                      "⚠️ График отправлен, но связь с сообщением не сохранилась. Обратитесь к суперадмину.")
        except Exception:
            if action == "send":
                debug.exception("Не удалось опубликовать месячный график")
                notice = "❌ График не удалось отправить. Проверьте доступ бота к чату и повторите."
            else:
                debug.exception("Не удалось открыть экран публикации графика")
                notice = "❌ Не удалось открыть экран публикации. Вернитесь к графику и повторите."
        else:
            if result is None:
                await _answer_callback(callback)
                return
            notice = publication_delivery_notice(result)
            if not result["pinned"]:
                notice += "\n⚠️ Закрепить сообщение не удалось. Проверьте права бота."
            if result.get("publication_cleanup_failed"):
                notice += "\n⚠️ Telegram не позволил удалить прежний график."
            notice += await publication_fragment_notice(registry, service_id, result)
            if result.get("unsent_notice"):
                async def send_private_part(chat, body, **kwargs):
                    if not is_service_admin(actor_id, service_id):
                        raise PermissionError
                    return await message.answer(body, **kwargs)

                try:
                    await send_telegram_screen(
                        send_private_part, actor_id,
                        "⚠️ Сообщение с изменениями в чат не ушло. Перешлите его участникам:\n\n"
                        + result["unsent_notice"], limit=TELEGRAM_TEXT_LIMIT,
                    )
                except (PermissionError, TelegramAPIError, OSError, sqlite3.Error):
                    await _notify_admin(
                        context.bot, context.admin_id,
                        f"{service_label(service)} › График › {publication_month}\n\n"
                        "⚠️ В чат не ушло сообщение об изменениях.\n\n" + result["unsent_notice"],
                        debug,
                    )
            if (not is_service_admin(actor_id, service_id) or actor_id in pending_inputs
                    or not publication_screen_is_current()):
                await message.answer(notice, parse_mode=None)
                return
            try:
                await clean_previous_menu(message, debug)
                if actor_id in pending_inputs or not publication_screen_is_current():
                    await message.answer(notice, parse_mode=None)
                    return
                month = date.fromisoformat(pending["month"] + "-01")
                if result.get("max_failed") or result.get("telegram_failed"):
                    await show_publication_composer(
                        message, actor_id, registry.get_service(service_id), month, pending["extra"],
                        retry_mode=pending["mode"],
                        notice=notice + "\nПроверьте предпросмотр перед повторной отправкой.",
                    )
                else:
                    await show_month_graph(message, actor_id, service_id, month=month, notice=notice)
            except Exception:
                debug.exception("Не удалось открыть график после публикации")
                await message.answer(
                    f"{notice}\n⚠️ Не удалось открыть график. Откройте раздел «График» повторно.",
                )
            return
        active = pending_inputs.get(actor_id)
        shown = False
        if (active is None or active is pending) and publication_screen_is_current():
            pending_inputs.pop(actor_id, None)
            await clean_previous_menu(message, debug)
            async with dialog_locks.setdefault(actor_id, asyncio.Lock()):
                if actor_id not in pending_inputs and publication_screen_is_current():
                    back_arg = (
                        f"{publication_month.replace('-', '')}.0" if publication_month else None
                    )
                    await _send_dialog_locked(
                        message, notice, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            readiness_button("⬅️ К графику", "month", service_id, back_arg),
                        ]]),
                    )
                    shown = True
        if action == "send" and not shown:
            await message.answer(notice, parse_mode=None)
        if action != "send":
            await _answer_callback(callback)

    async def show_readiness(
        message: Message, service_id: str, notice: str | None = None, *, owns_screen=None, on_stale=None,
        back_month: str | None = None,
    ) -> None:
        """Карточка служения → «📅 График»: опрос готовности и график месяца
        (этап 5)."""
        registry = service_registry()
        service = registry.get_service(service_id) if registry else None
        if service is None:
            await _send_dialog(
                message, "Служение не найдено.", parse_mode=None,
                _dialog_guard=owns_screen, _dialog_fallback=on_stale or notice,
            )
            return
        tz = context.timezone
        now = datetime.now(tz)
        settings = registry.get_readiness_settings(service_id)
        year, month = readiness.target_month(now.date())
        start, deadline = readiness.schedule(settings, year, month, tz)
        run = registry.get_readiness_run(
            service_id, f"{year:04d}-{month:02d}"
        )
        title = month_title(year, month)
        month_arg = f"{year:04d}{month:02d}"
        weekdays = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
        key_month = f"{year:04d}-{month:02d}"
        early_plan = registry.get_schedule_plan(service_id, key_month)
        planned_free = early_plan is not None and early_plan["run_id"] is None
        # Автозапуск месяца не состоялся: попытка не удалась, окно прошло
        # или автозапуск выключен и время прошло, — а опроса и графика без
        # опроса нет.
        failed = run is None and registry.has_readiness_notice(
            service_id, key_month, "launch"
        )
        missed = run is None and not planned_free and (
            failed or now >= deadline
            or (now >= start and not settings["enabled"])
        )

        def autostart_lines() -> list[str]:
            when_start = (
                f"{weekdays[start.weekday()]} {start:%d.%m} в "
                f"{settings['start_time']}"
            )
            when_end = (
                f"{weekdays[deadline.weekday()]} {deadline:%d.%m} в "
                f"{settings['deadline_time']}"
            )
            if missed:
                if failed:
                    head = (
                        f"▶️ Автозапуск {when_start} не удался — повторно "
                        "бот не запускает."
                    )
                elif not settings["enabled"]:
                    head = (
                        f"▶️ Автозапуск выключен — опрос на {title} не "
                        f"запускался (окно: {when_start} – {when_end})."
                    )
                elif settings.get("enabled_at") and datetime.fromisoformat(
                    settings["enabled_at"]
                ) > start:
                    # Включён после начала окна — этот месяц не ожидался.
                    head = (
                        f"▶️ Автозапуск включён после времени запуска "
                        f"({when_start}) — опрос на {title} не запускался."
                    )
                else:
                    head = (
                        f"▶️ Опрос на {title} ожидался {when_start} – "
                        f"{when_end} — сроки прошли, опрос не запускался."
                    )
                return [
                    head, f"⏳ Срок опроса: {settings['duration_days']} дн.",
                ]
            return [
                f"▶️ Запуск: {when_start} (последняя полная неделя)",
                f"⏳ Срок: {settings['duration_days']} дн. → {when_end}",
            ]
        lines = [
            f"🗳 {service_label(service)} › График › Опрос",
            "",
            "🗳 Опрос готовности — автозапуск: " + (
                "🟢 включён" if settings["enabled"]
                else "🔴 выключен (запуск только вручную)"
            ),
            *autostart_lines(),
            "🔔 Напомнить не ответившим: " + (
                f"за {settings['remind_days']} дн. до срока"
                if settings["remind_days"] else "выключено"
            ),
            "📡 Чат: " + (
                "привязан" if service.get("group_chat_id")
                else "⚠️ не привязан — опрос не запустится"
            ),
            "",
        ]
        rows: list[list[InlineKeyboardButton]] = []
        plan = registry.get_schedule_plan(service_id, f"{year:04d}-{month:02d}")

        def plan_status(plan: dict) -> str:
            return "📋 График: " + (
                "черновик, не утверждён" if plan["approved"] is None
                else "есть неутверждённые правки" if plan["draft_changed"]
                else "✅ утверждён"
            ) + (" (без опроса)" if plan["run_id"] is None else "")

        # График без опроса — пока опроса месяца нет или он пропущен.
        free_plan = plan if plan is not None and plan["run_id"] is None and (
            run is None or run["status"] == "skipped"
        ) else None
        if run is None:
            lines.append(
                f"Опрос на {title}: ещё не запускался"
                + (
                    " — график составлен без опроса, автоматически опрос "
                    "не запустится (запуск вручную составит график по "
                    "ответам заново)."
                    if free_plan is not None else "."
                )
            )
            if missed and not service.get("enabled", True):
                lines.append(
                    "❗ Служение выключено — опрос не запустится. Включите "
                    "служение или составьте график без опроса («🧮 "
                    "Составить без опроса») и отправьте его."
                )
            elif missed and not service.get("group_chat_id"):
                lines.append(
                    "❗ Чат служения не привязан — опрос не запустится. "
                    "Привяжите чат или составьте график без опроса («🧮 "
                    "Составить без опроса»)."
                )
            elif missed:
                lines.append(
                    "❗ Сейчас нужно запустить опрос вручную («🗳 Запустить "
                    "опрос») или составить график без опроса («🧮 Составить "
                    "без опроса») и отправить его."
                )
            rows.append([
                readiness_button(
                    f"🗳 Запуск {title.split()[0][:3].capitalize()}",
                    "start", service_id, month_arg,
                ),
                readiness_button(
                    f"⏭ Пропуск {title.split()[0][:3].capitalize()}",
                    "skip", service_id, month_arg,
                ),
            ])
        elif run["status"] == "skipped":
            lines.append(
                f"Опрос на {title}: ⏭ пропущен — автоматически не "
                "запустится. График можно составить без опроса."
            )
            rows.append([
                readiness_button(
                    "↩️ Вернуть опрос", "unskip", service_id, month_arg
                ),
            ])
        elif run["status"] == "open":
            lines.append(
                f"Опрос на {title}: 🟢 идёт до "
                f"{readiness.local_text(run['deadline'], tz)}."
            )
            rows.append([
                readiness_button("📊 Ход опроса", "progress", service_id, month_arg),
                readiness_button("⏳ +1 день", "extend", service_id, month_arg),
                readiness_button("⏹ Завершить", "finish", service_id, month_arg),
            ])
        else:
            lines.append(f"Опрос на {title}: ✅ завершён.")
            if plan is not None and plan["run_id"] == run["id"]:
                lines.append(plan_status(plan))
            rows.append([
                readiness_button("📋 График", "plan", service_id, month_arg),
                readiness_button("📊 Итог опроса", "progress", service_id, month_arg),
            ])
        if free_plan is not None:
            lines.append(plan_status(free_plan))
        window = (settings["day_from"], settings["day_to"])
        range_options = readiness.uses_window_options(
            registry.plan_tasks(service_id), settings
        )
        next_format = (
            "диапазоны" if range_options else
            readiness.POLL_FORMAT_LABELS[readiness.poll_format(settings)].lower()
        )
        lines.append("📆 Дни служения: " + DAY_WINDOWS.get(window, "свои"))
        lines.append(
            "🔢 Служений в месяц: "
            + month_limit_label(service_month_limit(registry, service_id))
        )
        lines.append(
            "⚖️ Приоритет графика: "
            + readiness.ALLOCATION_PRIORITY_LABELS[
                settings["allocation_priority"]
            ]
        )
        if run is not None and run["status"] == "open":
            current_options = run.get("options") or []
            current_range = any("window" in option for option in current_options)
            current_format = (
                "plain" if any(option.get("hide_task_names") for option in current_options) else
                "dates" if any(option.get("date_only") for option in current_options) else "tasks"
            )
            lines.append(
                "🗳 Наоборот в текущем опросе: " + (
                    "включён — отмеченные даты недоступны"
                    if run["reverse_poll"]
                    else "выключен — отмеченные даты доступны"
                )
            )
            lines.append(
                "📋 Варианты текущего опроса: "
                + ("диапазоны" if current_range else
                   readiness.POLL_FORMAT_LABELS[current_format].lower())
            )
            lines.append(
                "⚙️ Следующий опрос: «Наоборот» "
                + ("включён" if settings["reverse_poll"] else "выключен")
                + ", варианты — "
                + next_format
            )
        else:
            lines.append(
                "🗳 Наоборот: " + (
                    "включён — отмеченные даты недоступны"
                    if settings["reverse_poll"]
                    else "выключен — отмеченные даты доступны"
                )
            )
            lines.append(
                "📋 Варианты: "
                + next_format
            )
        current_key = f"{now.year:04d}-{now.month:02d}"
        current_plan = registry.get_schedule_plan(service_id, current_key)
        current_run = registry.get_readiness_run(service_id, current_key)
        current_title = month_title(now.year, now.month).split()[0].capitalize()
        target_month_short = title.split()[0][:3].capitalize()
        current_graph_action = (
            "plan" if plan_current(current_run, current_plan) else "cgraph"
        )
        if run is not None and run["status"] == "open":
            target_graph_action = "pprev"
            target_graph_text = f"📊 График {target_month_short}"
        elif free_plan is not None:
            target_graph_action = "plan"
            target_graph_text = f"📋 График {target_month_short} (авто)"
        elif run is not None and run["status"] == "closed" and plan is not None:
            target_graph_action = "plan"
            target_graph_text = f"📋 График {target_month_short}"
        else:
            target_graph_action = "pfree"
            target_graph_text = f"🧮 График {target_month_short} (авто)"

        rows = [
            [
                readiness_button(
                    "🔕 Выключить" if settings["enabled"] else "🟢 Включить",
                    "toggle", service_id,
                ),
                readiness_button("👁 Обзор", "overview", service_id),
            ],
            *rows,
            [
                readiness_button(
                    (
                        "↔️ След. «Наоборот» вкл"
                        if settings["reverse_poll"] else
                        "↔️ След. «Наоборот» выкл"
                    )
                    if run is not None and run["status"] == "open"
                    else (
                        "↔️ «Наоборот» вкл" if settings["reverse_poll"]
                        else "↔️ «Наоборот» выкл"
                    ),
                    "rev", service_id,
                ),
                readiness_button("📝 Тексты", "texts", service_id),
                readiness_button(
                    "📋 След. варианты"
                    if run is not None and run["status"] == "open"
                    else "📋 Варианты",
                    "format", service_id,
                ),
            ],
            [
                readiness_button("⏳ Срок", "dur", service_id),
                readiness_button("🕒 Начало", "time", service_id),
                readiness_button("🏁 Окончание", "dlt", service_id),
            ],
            [
                readiness_button("👥 Команда", "people", service_id, "o"),
                readiness_button("🔢 В месяц", "lim", service_id),
                readiness_button("🔔 Напоминание", "rem", service_id),
            ],
            [
                readiness_button("📆 Дни служения", "days", service_id),
                readiness_button("📅 Свой день", "own", service_id),
            ],
            [
                readiness_button(
                    f"📋 График {current_title}", current_graph_action,
                    service_id, current_key.replace("-", ""),
                ),
                readiness_button(
                    target_graph_text, target_graph_action, service_id,
                    month_arg,
                ),
            ],
            [
                readiness_button(
                    "⬅️ К графику", "month", service_id, f"{back_month}.0" if back_month else None,
                ),
                readiness_button("❓ Справка", "help", service_id, back_month),
            ],
        ]
        if run is not None and run["status"] == "open":
            rows.append([
                readiness_button("📋 Предварительный график", "pprev",
                                 service_id, month_arg),
                readiness_button("🔄 Перезапустить", "restart", service_id,
                                 month_arg),
            ])
        elif run is not None and run["status"] == "closed":
            rows.append([
                readiness_button("▶️ Запустить заново", "restart", service_id,
                                 month_arg),
            ])
        if notice:
            lines = [notice, ""] + lines
        await _send_dialog(
            message,
            "\n".join(lines),
            _dialog_guard=owns_screen, _dialog_fallback=on_stale or notice,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            _dialog_keep_rows=True,
            # Экран раздела — одним сообщением (кнопки под всем текстом).
            _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
            _dialog_error_navigation=False,
            parse_mode=None,
        )

    async def show_readiness_overview(message: Message, service_id: str) -> None:
        """Preview the actual intro, Telegram poll question, and options."""
        registry = service_registry()
        service = registry.get_service(service_id)
        if service is None:
            await _send_dialog(message, "Служение не найдено.", parse_mode=None)
            return
        now = datetime.now(context.timezone)
        year, month = readiness.target_month(now.date())
        key = f"{year:04d}-{month:02d}"
        settings = registry.get_readiness_settings(service_id)
        run = registry.get_readiness_run(service_id, key)
        deadline = readiness.preview_deadline(
            run, settings, year, month, now,
        )
        options = readiness.poll_options(
            registry, service_id, year, month,
            validate_limit=False,
        )
        range_poll = any("window" in option for option in options)
        intro = readiness.intro_text(
            service, registry.readiness_people(service_id), year, month,
            deadline, context.timezone, settings.get("intro_template"),
            readiness.phrase(settings, "own_days"), settings["reverse_poll"],
            range_poll=range_poll,
        )
        question = readiness.question_text(
            service, year, month, settings.get("question_template"),
            settings["reverse_poll"],
            range_poll=range_poll,
        )
        note = readiness.grouped_options_note(options)
        if note and not settings.get("intro_template"):
            intro += "\n\n" + note
        labels = [item["label"] for item in options]
        labels.append(readiness.AVAILABLE_ALL_LABEL)
        labels.append(readiness.phrase(settings, "cant"))
        limit_note = (
            f"⚠️ Получилось {len(labels)} вариантов, Telegram допускает не более "
            "12. Для запуска выберите «Варианты» → «Только даты» "
            "или измените дни задач.\n\n"
            if len(labels) > 12 else ""
        )
        chat_note = (
            "⚠️ Чат служения не привязан — опрос не удастся отправить.\n\n"
            if not service.get("group_chat_id") else ""
        )
        text = (
            f"👁 Обзор опроса · {service_label(service)} · "
            f"{month_title(year, month)}\n\n"
            f"{limit_note}"
            f"ℹ️ {readiness.preview_note(run, settings, year, month, now)}\n"
            "При запуске вручную срок рассчитывается заново от текущего "
            "времени.\n\n"
            "💬 Сообщение перед опросом:\n"
            f"{intro}\n\n"
            "📊 Опрос в Telegram:\n"
            f"{question}\n\n"
            "Варианты ответа (можно выбрать несколько):\n"
            + "\n".join(f"• {label}" for label in labels)
            + "\n\nℹ️ Это только предпросмотр — сообщения в чат не отправлены."
        )
        await _send_dialog(
            message, chat_note + text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                readiness_button("⬅️ К опросу", "open", service_id),
            ]]),
            _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
            _dialog_error_navigation=False,
            parse_mode=None,
        )

    READINESS_TEXTS = {
        "intro": (
            "intro_template", "📝 Текст опроса",
            "Сообщение в чате служения перед опросом.", READINESS_INTRO_HELP,
        ),
        "rem": (
            "reminder_template", "💬 Текст напоминания",
            "Личное сообщение тем, кто не ответил, за «Напоминание» дней "
            "до срока.", READINESS_REMINDER_HELP,
        ),
        "q": (
            "question_template", "❓ Вопрос опроса",
            "Вопрос над вариантами опроса в чате служения (до 300 "
            "символов).", READINESS_QUESTION_HELP,
        ),
        "chat": (
            "chat_reminder_template", "📣 Напоминание в чат",
            "Общее сообщение в чате служения (ответом на опрос) в день "
            "напоминания — без имён, для всех, кто ещё не проголосовал.",
            READINESS_REMINDER_HELP,
        ),
        "done": (
            "closed_template", "✅ Текст завершения",
            "Сообщение в чате служения (ответом на опрос), когда опрос "
            "завершён.", READINESS_CLOSED_HELP,
        ),
        "pub": (
            "plan_title_template", "📅 Заголовок графика",
            "Первая строка графика в чате служения, когда график "
            "утверждён.", PLAN_TITLE_HELP,
        ),
        "pubupd": (
            "plan_update_template", "📅 Заголовок обновления",
            "Первая строка графика в чате служения, когда опубликованный "
            "график изменили.", PLAN_TITLE_HELP,
        ),
    }
    # Короткие фразы — тоже тексты («ph.<имя>»), поле в настройках — phrases.
    for _name, (_default, _fields, _limit, _label) in READINESS_PHRASES.items():
        READINESS_TEXTS[f"ph.{_name}"] = (
            "phrases", f"🔤 «{_default}»", _label, tuple(sorted(_fields)),
        )

    def readiness_text_value(settings: dict, kind: str) -> str | None:
        """Свой текст шаблона или фразы (None — встроенный)."""
        if kind.startswith("ph."):
            return settings["phrases"].get(kind[3:])
        return settings[READINESS_TEXTS[kind][0]]

    def save_readiness_text(
        registry, actor_id: int, service_id: str, kind: str, text: str | None,
    ) -> None:
        if kind.startswith("ph."):
            registry.set_readiness_phrase(actor_id, service_id, kind[3:], text)
        else:
            registry.set_readiness_settings(
                actor_id, service_id, **{READINESS_TEXTS[kind][0]: text}
            )

    def text_service_ref(service_id: str) -> str:
        # "!" cannot occur in a catalog ID. Resolve before checking admin rights.
        return "!" + hashlib.sha256(service_id.encode()).hexdigest()[:16]

    def text_button(label, action, service_id, kind=None, *, origin=None):
        # Keep the graph month and page through nested template screens.
        arg = f"{kind or ''}~{origin}" if origin else kind
        button = readiness_button(label, action, service_id, arg)
        if len(button.callback_data.encode()) > 64:
            return readiness_button(label, action, text_service_ref(service_id), arg)
        return button

    async def show_readiness_phrases(message: Message, service_id: str, *, origin=None) -> None:
        """«🔤 Фразы»: короткие слова и фразы в сообщениях участникам."""
        settings = service_registry().get_readiness_settings(service_id)
        lines = [
            "🔤 Фразы", "",
            "Короткие слова в сообщениях для участников — их можно заменить "
            "своими. ✏️ — своя фраза, ⚪ — встроенная.", "",
        ]
        rows = []
        for name, (default, _, _, label) in READINESS_PHRASES.items():
            own = settings["phrases"].get(name)
            lines.append(
                f"{'✏️' if own else '⚪'} {label}: «{own or default}»"
            )
            rows.append([text_button(
                f"🔤 {own or default}"[:40], "tpl", service_id, f"ph.{name}", origin=origin
            )])
        rows.append([text_button("⬅️ К текстам", "texts", service_id, origin=origin)])
        await _send_dialog(
            message, "\n".join(lines),
            _dialog_guard=lambda: is_service_admin(message.chat.id, service_id),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
            parse_mode=None,
        )

    async def show_readiness_texts(
        message: Message, service_id: str, *, origin=None,
    ) -> None:
        """«📝 Тексты» раздела «📅 График»: все шаблоны опроса."""
        registry = service_registry()
        settings = registry.get_readiness_settings(service_id)
        rows = []
        lines = ["📝 Тексты опроса и графика", "",
                 "✏️ — свой текст, ⚪ — встроенный."]
        for kind in ("intro", "q", "rem", "chat", "done", "pub", "pubupd"):
            field, title, about, _ = READINESS_TEXTS[kind]
            mark = "✏️" if settings[field] else "⚪"
            lines.append(f"{mark} {title} — {about}")
            rows.append([text_button(title, "tpl", service_id, kind, origin=origin)])
        own_phrases = len(settings["phrases"])
        lines.append(
            "🔤 Фразы — короткие слова в сообщениях участникам"
            + (f" (своих: {own_phrases})" if own_phrases else "") + "."
        )
        rows.append([text_button("🔤 Фразы", "phr", service_id, origin=origin)])
        rows.append([
            text_button("⬅️ К графику", "month", service_id, origin)
            if origin else text_button("⬅️ К опросу", "open", service_id)
        ])
        await _send_dialog(
            message, "\n".join(lines),
            _dialog_guard=lambda: is_service_admin(message.chat.id, service_id),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
            parse_mode=None,
        )

    async def show_readiness_text(
        message: Message, service_id: str, kind: str,
        notice: str | None = None, *, origin=None,
    ) -> None:
        registry = service_registry()
        service = registry.get_service(service_id) if registry else None
        if service is None or kind not in READINESS_TEXTS:
            await _send_dialog(message, "Настройка устарела.", parse_mode=None)
            return
        field, title, about, _ = READINESS_TEXTS[kind]
        phrase_kind = kind.startswith("ph.")
        template = readiness_text_value(
            registry.get_readiness_settings(service_id), kind
        )
        default = READINESS_PHRASES[kind[3:]][0] if phrase_kind else {
            "intro": readiness.DEFAULT_READINESS_INTRO,
            "rem": readiness.DEFAULT_READINESS_REMINDER,
            "chat": readiness.DEFAULT_READINESS_CHAT_REMINDER,
            "q": readiness.DEFAULT_READINESS_QUESTION,
            "done": readiness.DEFAULT_READINESS_CLOSED,
            "pub": readiness.DEFAULT_PLAN_TITLE,
            "pubupd": readiness.DEFAULT_PLAN_UPDATE_TITLE,
        }[kind]
        lines = [
            f"{service_label(service)} › График › {'Тексты' if origin else 'Опрос'} › {title}",
            "",
            f"ℹ️ {about}",
            "",
            "Текущий текст:" if template else "Используется встроенный текст:",
            template or default,
        ]
        if notice:
            lines = [notice, ""] + lines
        rows = [[
            text_button("✏️ Изменить", "tpledit", service_id, kind, origin=origin),
        ]]
        if not phrase_kind:
            rows[0].append(
                text_button("👁 Предпросмотр", "tplprev", service_id, kind, origin=origin)
            )
        if template:
            rows[0].append(
                text_button("🔄 Вернуть встроенный", "tplreset",
                                 service_id, kind, origin=origin)
            )
        rows.append([
            text_button("⬅️ К фразам", "phr", service_id, origin=origin) if phrase_kind
            else text_button("⬅️ К текстам", "texts", service_id, origin=origin)
        ])
        await _send_dialog(
            message, "\n".join(lines),
            _dialog_guard=lambda: is_service_admin(message.chat.id, service_id),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
            parse_mode=None,
        )

    async def ask_readiness_text(
        message: Message, actor_id: int, service_id: str, kind: str,
        notice: str | None = None, *, origin=None,
    ) -> None:
        _, title, _, fields = READINESS_TEXTS[kind]
        pending_inputs[actor_id] = {
            "operation": "readiness_text",
            "origin": origin,
            "service_id": service_id,
            "kind": kind,
            "step": "readiness_text",
            "session_id": secrets.token_urlsafe(9),
        }
        text = (
            f"{title}: введите новый текст.\n\n"
            + template_fields_help(fields)
        )
        if notice:
            text = f"{notice}\n\n{text}"
        await _send_dialog(
            message, text,
            _dialog_guard=lambda: is_service_admin(message.chat.id, service_id),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                text_button(
                    "⬅️ Назад без изменения", "tpl", service_id, kind, origin=origin
                )
            ]]),
            parse_mode=None,
        )

    def schedule_display_options(registry, service_id: str) -> dict:
        settings = registry.get_readiness_settings(service_id)
        return {
            "window": (settings["day_from"], settings["day_to"]),
            "empty": readiness.phrase(settings, "empty"),
        }

    async def show_readiness_progress(
        message: Message, service: dict, run: dict, notice: str | None = None,
        *, from_auto: bool = False, owns_screen=None,
    ) -> None:
        """Ход опроса / итог; у ответивших вне состава — «➕ В состав»."""
        registry = service_registry()
        forecast_text = None
        if run["status"] == "open":
            forecast_plan, summary = await schedule_plan.prepare_draft(
                registry, run,
                getattr(context, "load_upcoming_service_events", None), debug,
            )
            forecast_text = schedule_plan.plan_text(
                service_label(service), schedule_plan.visible_schedule(registry, forecast_plan), summary,
                context.timezone,
                **schedule_display_options(registry, service["id"]),
                status_override=(
                    "⏳ Предварительный — опрос идёт; окончательный "
                    "составится после завершения, тогда его можно "
                    "поправить и утвердить"
                ),
            )
        else:
            summary = await asyncio.to_thread(
                readiness.summarize, registry, run, with_plan=False,
            )
        reminder = None
        if run["status"] == "open":
            reminder = readiness.reminder_line(
                run, registry.get_readiness_settings(service["id"]),
                datetime.now(context.timezone), context.timezone,
                readiness.reminder_sent(registry, run),
            )
        text = readiness.progress_text(
            service_label(service), run, summary, context.timezone, reminder,
            forecast_text,
        )
        if notice:
            text = f"{notice}\n\n{text}"
        year, month = readiness.month_of(run)
        rows = [
            [readiness_button(
                f"➕ {readiness.outside_name(answer)} в состав"[:60],
                "addm", service["id"],
                f"{year:04d}{month:02d}.{answer['telegram_id']}",
            )]
            for answer in (() if from_auto else summary.outside[:20])
        ]
        if run["status"] == "closed":
            rows.append([readiness_button(
                "📋 График", "plan", service["id"], f"{year:04d}{month:02d}"
            )])
        rows.append([
            readiness_button("⬅️ К графику", "month", service["id"], f"{year:04d}{month:02d}.0")
            if from_auto else readiness_button("⬅️ К опросу", "open", service["id"]),
        ])
        await _send_dialog(
            message, text,
            _dialog_guard=owns_screen,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
            parse_mode=None,
        )

    async def show_readiness_member(
        message: Message, actor_id: int, service_id: str,
        notice: str | None = None,
    ) -> None:
        """«➕ В состав»: выбор задач ответившего вне состава."""
        pending = pending_inputs.get(actor_id) or {}
        tasks = pending.get("tasks", [])
        selected = pending.get("selected", [])
        lines = [
            f"➕ {pending.get('name')} · в состав",
            "",
            "Отметил(а): " + (
                ", ".join(
                    date.fromisoformat(day).strftime("%d.%m")
                    for day in pending.get("dates", [])
                ) or "не сможет в этом месяце"
            ),
            "Выберите задачи — по ним бот будет ставить человека в график.",
        ]
        if notice:
            lines = [notice, ""] + lines
        token = pending.get("token", "")
        buttons = [
            readiness_button(
                f"{'☑️' if task in selected else '⬜'} {task}"[:60],
                "addmt", service_id, f"{token}.{index}",
            )
            for index, task in sort_tasks_for_display(
                enumerate(tasks), service_id, name=lambda pair: pair[1],
            )
        ]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        rows.append([readiness_button("✅ Сохранить", "addms", service_id, token)])
        rows.append([readiness_button("⬅️ К опросу", "open", service_id)])
        await _send_dialog(
            message, "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            parse_mode=None,
        )

    PLAN_ACTIONS = {
        "plan", "precalc", "precalcok", "pedit", "pdate", "ptask", "pslot",
        "padd",
        "prem", "pclear", "pok", "pokok", "pfree", "pnew", "pday", "pdset",
        "pprev", "phelp", "pview", "pdayhelp", "pslotother", "pslotmain", "pslothelp",
        "pslotreturn", "pslotpage", "pbulkinit", "pquick", "pbulkdel", "pbulkkeep", "pbulktask",
        "pbulkback", "pbulkadd", "pbulksave",
    }

    def plan_month(arg: str | None, now: datetime) -> str | None:
        """Разрешаем месяцы графика и прошлый месяц для запоздалой правки."""
        value = (arg or "").split(".")[0]
        if len(value) != 6 or not value.isdigit():
            return None
        key = f"{value[:4]}-{value[4:]}"
        allowed = {
            *(f"{year:04d}-{number:02d}" for year, number in graph_months(now.date())),
            "{:04d}-{:02d}".format(*schedule_plan.previous_month(
                now.year, now.month
            )),
        }
        return key if key in allowed else None

    def plan_arg(plan: dict, *extra) -> str:
        """Аргумент кнопки: месяц, версия графика и номера даты / задачи."""
        return ".".join(
            [plan["month"].replace("-", ""), schedule_plan.revision(plan)]
            + [str(item) for item in extra]
        )

    plan_current = schedule_editor.plan_current

    async def load_plan(service_id: str, key: str) -> tuple[dict | None, dict | None]:
        """(опрос, график) закрытого опроса месяца; график создаётся при
        первом открытии (опрос закрыт до обновления бота)."""
        registry = service_registry()
        async with readiness.service_lock(service_id):
            # Под блокировкой: перезапуск мог только что заменить опрос.
            run = registry.get_readiness_run(service_id, key)
            plan = registry.get_schedule_plan(service_id, key)
            if plan is not None and plan.get("source") == "excel":
                # Закрытый опрос мог предшествовать импорту. Не заменяем импорт при открытии.
                return run, schedule_plan.sync_implicit_task(registry, plan)
            if run is None or run["status"] != "closed":
                # График без опроса — пока опрос месяца не идёт.
                if not plan_current(run, plan):
                    return run, None
                return run, schedule_plan.sync_implicit_task(registry, plan)
            plan = await schedule_plan.ensure_plan(
                registry, run,
                getattr(context, "load_upcoming_service_events", None), debug,
            )
        return run, plan

    async def plan_screen_summary(registry, plan, run):
        return await asyncio.to_thread(
            schedule_plan.plan_summary, registry, plan, run,
            draft=plan.get("approved") is None or bool(plan.get("draft_changed")),
        )

    async def show_plan(
        message: Message, service: dict, run: dict, plan: dict,
        notice: str | None = None, *, owns_screen=None, on_stale=None, summary=None,
    ) -> None:
        """«📋 График»: предложенный (или утверждённый) график месяца."""
        registry = service_registry()
        if summary is None:
            summary = await plan_screen_summary(registry, plan, run)
        text = schedule_plan.plan_text(
            service_label(service), schedule_plan.visible_schedule(registry, plan, working=True), summary,
            context.timezone, **schedule_display_options(registry, service["id"]),
        )
        if notice:
            text = f"{notice}\n\n{text}"
        month_arg = plan["month"].replace("-", "")
        service_id = service["id"]
        rows = [[
            readiness_button("✏️ Изменить", "pedit", service_id, month_arg),
            readiness_button(
                "🔄 Пересчитать", "precalc", service_id, plan_arg(plan)
            ),
        ]]
        if plan["approved"] is None:
            rows.append([
                readiness_button("✅ Утвердить", "pok", service_id, plan_arg(plan))
            ])
        elif plan["draft_changed"]:
            rows.append([readiness_button(
                "✅ Утвердить изменения", "pok", service_id, plan_arg(plan)
            )])
        target = "{:04d}{:02d}".format(
            *readiness.target_month(datetime.now(context.timezone).date())
        )
        if month_arg == target:
            # «➕ В состав» — только для опроса текущего месяца опроса.
            rows += [
                [readiness_button(
                    f"➕ {readiness.outside_name(answer)} в состав"[:60],
                    "addm", service_id, f"{target}.{answer['telegram_id']}",
                )]
                for answer in summary.outside[:20]
            ]
        current = datetime.now(context.timezone).date().replace(day=1)
        # A previous month is still editable, but has no month selector entry.
        back_month = month_arg if graph_month(month_arg, current) else None
        if plan.get("run_id") is None:
            back_month = f"{month_arg}.0" if back_month else None
        rows = editor_rows(message, service_id, plan["month"]) + rows
        rows.append([readiness_button("❓ Справка", "phelp", service_id, month_arg)])
        rows.append([readiness_button(
            "⬅️ К графику" if plan.get("run_id") is None else "⬅️ К опросу",
            "month" if plan.get("run_id") is None else "open",
            service_id, back_month,
        )])
        await _send_dialog(
            message, text, _dialog_guard=owns_screen,
            _dialog_fallback=notice if on_stale is None else on_stale,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
            parse_mode=None,
        )

    def period_buttons(buttons, kinds):
        if all(kind == "date" for kind in kinds):
            return [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
        return [[button] for button in buttons]

    def period_prompt(kinds):
        kinds = set(kinds)
        if kinds == {"date"}:
            return "дату"
        if kinds == {"week"}:
            return "неделю"
        return "дату или период" if "date" in kinds else "период"

    def draft_transfer_row(actor_id, plan, lines, *, source_day=None, period=None):
        if plan.get("approved") is None:
            return []
        try:
            options = schedule_plan.draft_replacement_options(
                service_registry(), plan, source_day=source_day,
            )
        except ValueError as exc:
            lines.append(f"⚠️ {exc}")
            return []
        if not options:
            return []
        errors = dict.fromkeys(o["error"] for o in options if o["error"])
        lines.extend(f"⚠️ {error}" for error in errors)
        lines.append("🔁 Текущий Черновик отличается от актуального Графика с выполненными заменами.")
        if errors:
            return []
        token = secrets.token_urlsafe(8)
        pending_inputs[actor_id] = {
            "operation": "draft_transfer", "service_id": plan["service_id"],
            "month": plan["month"], "revision": schedule_plan.revision(plan),
            "options": options, "choices": {}, "token": token, "source_day": source_day,
        }
        label = f"Перенести замены за {period}" if source_day else "Перенести замены в черновик"
        return [[readiness_button(label, "pxfer", plan["service_id"], token)]]

    async def show_plan_dates(message: Message, service: dict, plan: dict,
                              actor_id: int, owner, notice: str = "") -> None:
        service_id = service["id"]
        month_arg = plan["month"].replace("-", "")
        people = {p["key"]: p for p in service_registry().readiness_people(service_id)}
        shown = schedule_plan.visible_schedule(
            service_registry(), schedule_plan.draft_display(plan, list(people.values())),
        )
        gaps = schedule_plan.gaps(shown)
        buttons, kinds = [], []
        for index, day in enumerate(plan["dates"]):
            kind, label = schedule_plan.plan_period(shown, day, people)
            kinds.append(kind)
            short = date.fromisoformat(day).strftime("%d.%m")
            mark = "⚠️ " if any(gap.startswith(f"⚠️ {short} ") for gap in gaps) else ""
            buttons.append(readiness_button(
                f"{mark}🗓 {label}", "pdate", service_id, plan_arg(plan, index)
            ))
        rows = editor_rows(message, service_id, plan["month"]) + period_buttons(buttons, kinds)
        lines = [f"✏️ {service_label(service)} › График › Изменить"]
        if notice:
            lines.append(notice)
        lines.append(f"Выберите {period_prompt(kinds)}.")
        rows.extend(draft_transfer_row(actor_id, plan, lines))
        rows.append([readiness_button("⬅️ К графику", "plan", service_id, month_arg)])
        owner.pending = pending_inputs.get(actor_id)
        await _send_dialog(
            message, "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_guard=lambda: owns_plan_screen(actor_id, owner),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            parse_mode=None,
        )

    async def transfer_to_draft(callback, service, actor_id, arg, now, owner):
        service_id = service["id"]
        pending = pending_inputs.get(actor_id) or {}
        token, _, choice = (arg or "").partition(".")
        if (pending.get("operation") != "draft_transfer"
                or pending.get("service_id") != service_id
                or pending.get("token") != token
                or not plan_month(pending["month"].replace("-", ""), now)
                or (choice not in {"yes", "no"} if "index" in pending else bool(choice))):
            await answer_quietly(callback, "⚠️ Экран устарел — откройте черновик заново.")
            return
        registry = service_registry()
        source_id = getattr(callback.message, "message_id", None)
        async with readiness.service_lock(service_id):
            if (not owns_plan_screen(actor_id, owner) or pending.get("token") != token
                    or (source_id is not None and source_id != owner.screen)):
                await answer_quietly(callback, "⚠️ Экран устарел.")
                return
            month = pending["month"]
            plan = registry.get_schedule_plan(service_id, month)
            if not plan_current(registry.get_readiness_run(service_id, month), plan):
                await answer_quietly(callback, "⚠️ Откройте график заново.")
                return
            source_day = pending.get("source_day")
            options = pending["options"]
            choices = pending["choices"]
            if choice:
                choices[pending["index"]] = choice == "yes"
            index = next((i for i, o in enumerate(options)
                          if o["conflict"] and i not in choices), None)
            if index is None:
                pending_inputs.pop(actor_id, None)
                owner.pending = None
                try:
                    plan = registry.transfer_draft_replacements(
                        actor_id, service_id, month, pending["revision"], options, choices,
                        source_day=source_day,
                    )
                except ValueError as exc:
                    notice = f"⚠️ {exc}"
                    plan = registry.get_schedule_plan(service_id, month)
                else:
                    owner.transfer_saved = any(choices.get(i, True) for i in range(len(options)))
                    notice = ("✅ Замены перенесены в черновик. Проверьте и утвердите график."
                              if owner.transfer_saved
                              else "Черновик оставлен без изменений.")
            else:
                token = secrets.token_urlsafe(8)
                pending.update(index=index, token=token)
                item = options[index]
                people = {p["key"]: p for p in registry.readiness_people(service_id)}
                keys = set(item["current"]) | set(item["proposed"])
                names = {key: people.get(key, {}).get("name", schedule_plan.assignment_name(key))
                         for key in keys}
                duplicates = {name for name in names.values() if list(names.values()).count(name) > 1}
                for key, name in names.items():
                    if name in duplicates:
                        person = people.get(key, {})
                        account = person.get("username") or person.get("telegram_id")
                        names[key] = f"{name} ({account or 'без привязки'})"

        await _answer_callback(callback)
        await clean_previous_menu(callback.message, debug)
        if not owns_plan_screen(actor_id, owner) or not is_service_admin(actor_id, service_id):
            return
        day_index = (plan["dates"].index(source_day)
                     if plan and source_day in plan["dates"] else None)
        if index is None:
            if day_index is not None:
                names = {p["key"]: p["name"] for p in registry.readiness_people(service_id)}
                await show_plan_day(
                    callback.message, actor_id, service_id, plan, day_index, names,
                    notice=notice, owner=owner,
                )
            elif plan is not None:
                await show_plan_dates(callback.message, service, plan, actor_id, owner, notice)
            else:
                await show_readiness(callback.message, service_id, notice)
            return

        def roster(field):
            dates = item[field + "_dates"]
            windows = item[field + "_windows"]
            labels = []
            for key in item[field]:
                label = names.get(key, key)
                if key in windows:
                    period = "–".join(date.fromisoformat(d).strftime("%d.%m") for d in windows[key])
                    label += f" ({period})"
                elif dates.get(key) and dates[key] != item["day"]:
                    label += f" ({date.fromisoformat(dates[key]):%d.%m})"
                labels.append(label)
            return ", ".join(labels) or "никого"

        await _send_dialog(
            callback.message,
            f"✏️ {service_label(service)} › График › Изменить › Перенос замен\n"
            f"{date.fromisoformat(item['day']):%d.%m} · {item['task']}\n"
            f"В черновике — {roster('current')}\n"
            f"С заменой — {roster('proposed')}",
            _dialog_guard=lambda: owns_plan_screen(actor_id, owner),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [readiness_button("Оставить черновик", "pxfer", service_id, token + ".no"),
                 readiness_button("Взять замену", "pxfer", service_id, token + ".yes")],
                [readiness_button("⬅️ Назад", "pdate", service_id, plan_arg(plan, day_index))
                 if day_index is not None else
                 readiness_button("⬅️ Назад", "pedit", service_id, month.replace("-", ""))],
            ]), _dialog_keep_rows=True, parse_mode=None,
        )

    no_enabled_editor_tasks = "Все задачи графика выключены. Проверьте раздел «Задачи»."

    def editor_task_buttons(plan, shown, action, arg):
        # Callback indices and revisions always refer to the unfiltered saved plan.
        positions = {task["name"]: i for i, task in enumerate(plan["tasks"])}
        return [
            readiness_button(
                f"{task_emoji(task['name'])} {task['name']}"[:60],
                action, plan["service_id"], plan_arg(plan, arg, positions[task["name"]]),
            )
            for task in schedule_plan.display_tasks(shown)
        ]

    async def show_plan_day(
        message: Message, actor_id: int, service_id: str, plan: dict, day_index: int,
        names: dict[str, str], *, notice="", owner=None,
    ) -> None:
        service = service_by_id(service_registry(), service_id)
        month_arg = plan["month"].replace("-", "")
        day = plan["dates"][day_index]
        registry = service_registry()
        old_pending = pending_inputs.get(actor_id)
        old_screen = (nav_state.get(actor_id) or {}).get("screen")
        run = registry.get_readiness_run(service_id, plan["month"])
        summary = await asyncio.to_thread(
            schedule_plan.plan_summary, registry, plan, run,
        )
        if (
            pending_inputs.get(actor_id) is not old_pending
            or (nav_state.get(actor_id) or {}).get("screen") != old_screen
        ):
            return
        if not is_service_admin(actor_id, service_id):
            raise PermissionError("Недостаточно прав.")
        fresh = registry.get_schedule_plan(service_id, plan["month"])
        if not plan_current(registry.get_readiness_run(service_id, plan["month"]), fresh) or (
            schedule_plan.revision(fresh) != schedule_plan.revision(plan)
        ):
            await _send_dialog(
                message, "⚠️ График изменился — откройте его заново.", parse_mode=None,
            )
            return
        people = summary.people
        plan = schedule_plan.draft_display(plan, people)
        by_key = {person["key"]: person for person in people}
        linked_names = {
            key: user_link(person.get("telegram_id"), display_name(person))
            for key, person in by_key.items()
        }
        shown = schedule_plan.visible_schedule(registry, plan, working=True)
        buttons = editor_task_buttons(fresh, shown, "ptask", day_index)
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        if buttons:
            rows.append([
                readiness_button("🗑 Удалить", "pquick", service_id,
                                 plan_arg(fresh, day_index, "remove")),
                readiness_button("➕ Добавить", "pquick", service_id,
                                 plan_arg(fresh, day_index, "add")),
            ])
        rows.append([
            readiness_button("⬅️ К датам", "pedit", service_id, month_arg),
            readiness_button("❓ Справка", "pdayhelp", service_id,
                             plan_arg(fresh, day_index)),
        ])
        lines = schedule_plan.plan_day_lines(
            shown, day, by_key, {**names, **linked_names},
            mark=lambda person, day, task: schedule_plan.plan_person_mark(
                plan, summary, by_key, person, day, task,
            ),
            **schedule_display_options(registry, service_id),
        )
        period = schedule_plan.plan_period(shown, day, by_key)[1]
        lines.insert(0, f"✏️ {service_label(service)} › График › Изменить › {period}")
        if any("*" in line or "°" in line for line in lines):
            lines += ["", "* — не ответил; ° — дата не отмечена в опросе."]
        if notice:
            lines.append(notice)
        lines.extend(["", "Выберите задачу или нажмите «Удалить» либо «Добавить»."
                      if buttons else no_enabled_editor_tasks])
        rows[:0] = draft_transfer_row(actor_id, fresh, lines, source_day=day, period=period)
        if owner is None:
            owner = SimpleNamespace(screen=old_screen)
        owner.pending = pending_inputs.get(actor_id)
        await _send_dialog(
            message, "\n".join(lines),
            _dialog_guard=lambda: owns_plan_screen(actor_id, owner),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            parse_mode=None,
        )

    def remove_plan_assignments(
        day_slots: dict, chosen: list[tuple[str, str]], new_members: dict | None = None,
    ) -> None:
        for task, key in chosen:
            day_slots[task].remove(key)
        if not new_members:
            return
        # A Telegram user added in this draft gets only the bindings that
        # are still assigned when the editor saves.
        for uid, member in list(new_members.items()):
            tasks = member["tasks"] if "tasks" in member else [member["task"]]
            remaining = [task for task in tasks if member["name"] in day_slots.get(task, ())]
            if not remaining:
                del new_members[uid]
            elif "tasks" in member:
                member["tasks"] = remaining

    def copy_plan_slots(slots: dict) -> dict:
        return {
            day: {task: list(people) for task, people in tasks.items()}
            for day, tasks in slots.items()
        }

    def parse_plan_numbers(value: str, count: int) -> list[int]:
        value = value.strip()
        if not value:
            return []
        parts = [part.strip() for part in value.split(",")]
        if any(not part.isdigit() for part in parts):
            raise ValueError(
                "Введите номера цифрами через запятую, например 1, 3."
            )
        indexes = [int(part) - 1 for part in parts]
        if any(index < 0 or index >= count for index in indexes):
            raise ValueError(f"Укажите номера от 1 до {count}.")
        return list(dict.fromkeys(indexes))

    def bulk_busy_people(plan, day, task):
        # A weekly bundle alone does not permit a second assignment in this
        # editor. A duty and its anchor, however, may share one participant.
        return set(schedule_plan.busy_on(plan, day, task)) | set(
            schedule_plan.slot_people(plan, day, task)
        )

    def bulk_staged_keys(plan, working, day):
        return {
            key for task, keys in working.get(day, {}).items()
            for key in keys if key not in plan["slots"].get(day, {}).get(task, ())
        }

    def bulk_owner_conflict(plan, day, task, key, account):
        # Removing and re-adding the same key in one batch looks like an
        # unchanged slot to the registry, which keeps the original owner.
        return any(
            owner["sunday"] == day and owner["task"] == task and owner["key"] == key
            and owner["telegram_id"] != account
            for owner in plan.get("editor_owners") or ()
        )

    bulk_owner_notice = (
        "У этого имени изменился аккаунт. Сначала сохраните удаление, "
        "затем назначьте участника заново."
    )

    async def show_plan_bulk_editor(
        message: Message, actor_id: int, service: dict, run: dict, plan: dict,
        day_index: int, task_index: int | None, *, pending: dict | None = None,
        notice: str | None = None, quick_stage: str | None = None,
    ) -> None:
        """Изменение участников дня с выбором задачи только перед добавлением."""
        registry = service_registry()
        day = plan["dates"][day_index]
        if pending is None:
            pending = {
                "operation": "readiness_plan", "step": "plan_remove_numbers",
                "service_id": service["id"], "month": plan["month"],
                "day": day,
                "task": (
                    plan["tasks"][task_index]["name"]
                    if task_index is not None else None
                ),
                "day_index": day_index, "task_index": task_index,
                "revision": schedule_plan.revision(plan),
                "token": secrets.token_urlsafe(5),
                "working_slots": copy_plan_slots(plan["slots"]),
                "day_assignments": [], "selected": [], "selected_keys": [],
                "stage": "remove",
                "bulk_editor": True,
            }
            if quick_stage is not None:
                pending["quick"] = True
                pending["stage"] = "remove" if quick_stage == "remove" else "task"
        pending_inputs[actor_id] = pending
        render_token = secrets.token_urlsafe(8)
        pending["render_token"] = render_token
        old_screen = (nav_state.get(actor_id) or {}).get("screen")
        summary = await asyncio.to_thread(
            schedule_plan.plan_summary, registry, plan, run
        )
        if (
            pending_inputs.get(actor_id) is not pending
            or pending.get("render_token") != render_token
            or (nav_state.get(actor_id) or {}).get("screen") != old_screen
        ):
            return
        names = {person["key"]: person["name"] for person in summary.people}
        day = pending["day"]
        staged = {**plan, "slots": pending["working_slots"]}
        shown = schedule_plan.draft_display(staged, summary.people)
        resolve_aliases = shown["slots"] is not staged["slots"]
        shown = schedule_plan.visible_schedule(registry, shown, working=True)
        accounts = {p["key"]: p.get("telegram_id") for p in summary.people}
        previous = pending.get("candidate_accounts", {})
        staged_keys = bulk_staged_keys(plan, staged["slots"], day)
        stale = {key for key in staged_keys if previous.get(key) != accounts.get(key)}
        by_key = {p["key"]: p for p in summary.people if p["key"] not in stale}
        token_arg = plan_arg(plan, pending["token"])
        if pending["stage"] == "remove":
            linked_names = {
                key: user_link(person.get("telegram_id"), display_name(person))
                for key, person in by_key.items()
            }
            assignments = []
            # Removal numbers identify a duty, even when the publication
            # omits its heading and the same person serves on several duties.
            if len(shown["tasks"]) > 1:
                shown["schedule_labels"] = {normalized_name(task["name"]) for task in shown["tasks"]}
            lines = schedule_plan.plan_day_lines(
                shown, day, by_key, linked_names,
                mark=lambda person, day, task: "" if person in stale else schedule_plan.plan_person_mark(
                    shown, summary, by_key, person, day, task,
                ),
                numbered_assignments=assignments,
                **schedule_display_options(registry, service["id"]),
            )
            if resolve_aliases:
                # Numbering follows the displayed date groups. Delete by the original slot keys.
                originals = defaultdict(deque)
                for task, aliases in shown["slots"].get(day, {}).items():
                    for key, alias in zip(staged["slots"][day][task], aliases, strict=True):
                        originals[task, alias].append(key)
                assignments = [(task, originals[task, alias].popleft()) for task, alias in assignments]
            if pending["day_assignments"] != assignments:
                pending["day_assignments"] = assignments
                pending["selected"] = []
                pending["selected_keys"] = []
            if any("*" in line or "°" in line for line in lines):
                lines += ["", "* — не ответил; ° — дата не отмечена в опросе."]
            rows = [[
                readiness_button(
                    "🗑 Удалить выбранных", "pbulkdel", service["id"], token_arg
                ),
                readiness_button(
                    "➡️ Без удаления — к добавлению",
                    "pbulkkeep", service["id"], token_arg,
                ),
            ]]
            lines += [
                "", "Введите номера назначений через запятую.",
                "У каждого назначения свой номер. Остальные задачи сохранятся.",
            ]
            if pending.get("quick"):
                rows = []
            else:
                lines += [
                    "Затем нажмите «Удалить выбранных».",
                    "Если удалять не нужно, нажмите кнопку перехода к добавлению. "
                    "Задачу выберете на следующем шаге.",
                ]
            pending["step"] = "plan_remove_numbers"
            back_text = "⬅️ К дате"
            back_action = "pdate"
            back_arg = plan_arg(plan, plan["dates"].index(day))
        elif pending["stage"] == "task":
            buttons = editor_task_buttons(plan, shown, "pbulktask", pending["token"])
            lines = [
                f"➕ {date.fromisoformat(day):%d.%m}",
                "Выберите задачу, к которой добавить участников:" if buttons else no_enabled_editor_tasks,
            ]
            rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
            rows.append([readiness_button(
                "✅ Сохранить без добавления",
                "pbulksave", service["id"], token_arg,
            )])
            rows.append([readiness_button(
                "⬅️ К участникам дня", "pbulkback", service["id"], token_arg,
            )])
            pending["step"] = "plan_add_task"
            if pending.get("quick"):
                rows = rows[:-2]
                rows.append([readiness_button(
                    "⬅️ К дате", "pdate", service["id"],
                    plan_arg(plan, day_index),
                )])
            back_text = None
            back_action = None
            back_arg = None
        else:
            if not any(task["name"] == pending.get("task") for task in shown["tasks"]):
                pending["stage"] = "task"
                pending["task"] = None
                return await show_plan_bulk_editor(
                    message, actor_id, service, run, plan, day_index,
                    None, pending=pending,
                    notice="⚠️ Выберите задачу заново." if shown["tasks"] else None,
                )
            task_name = pending["task"]
            free, quiet, rest = schedule_plan.candidates(
                staged, summary, day, task_name, shown=shown,
            )
            busy = bulk_busy_people(staged, day, task_name)
            candidates = [
                person for person in (*free, *quiet, *rest)
                if person not in busy
                and (
                    not pending.get("quick")
                    or any(
                        item["key"] == person and task_name in item["tasks"]
                        for item in summary.people
                    )
                )
            ]
            selected_keys = pending.get("selected_keys", [])
            if selected_keys:
                if all(person in candidates and person in previous
                       and previous[person] == accounts[person] for person in selected_keys):
                    pending["selected"] = [
                        candidates.index(person) for person in selected_keys
                    ]
                else:
                    pending["selected"] = []
                    pending["selected_keys"] = []
                    notice = (
                        "⚠️ Список участников изменился. Выберите номера "
                        "заново."
                    )
            pending["candidate_keys"] = candidates
            # Refresh the list but keep the account chosen for every unsaved addition.
            pending["candidate_accounts"] = {
                **{key: uid for key, uid in accounts.items() if key not in staged_keys},
                **{key: uid for key, uid in previous.items() if key in staged_keys},
            }
            assigned = {key for people in staged["slots"].get(day, {}).values() for key in people}
            lines = [
                f"➕ {date.fromisoformat(day):%d.%m} · «{task_name}»",
                ("Выберите участника для этой задачи."
                 if assigned.intersection(candidates)
                 else "Участники, которые не назначены на этот день:"),
            ]
            lines.extend(
                f"{index}. {names.get(person, person)}"
                for index, person in enumerate(candidates, 1)
            )
            if not candidates:
                lines.append("Подходящих участников нет.")
            lines += [
                "",
                "Введите номера через запятую и нажмите «Добавить». "
                "Назначенные участники не будут заменены. Ручное добавление "
                "может превысить число мест для автоматического распределения.",
            ]
            rows = [[
                readiness_button(
                    "➕ Добавить выбранных", "pbulkadd", service["id"], token_arg
                ),
                readiness_button("✅ Сохранить", "pbulksave", service["id"], token_arg),
            ]]
            if pending.get("quick"):
                lines[-1] = (
                    "Введите номера через запятую, например 1, 3. "
                    "Изменение сохранится сразу в рабочем графике."
                )
                rows = []
            rows.append([readiness_button(
                "➕ Другой человек из Telegram", "pnew", service["id"],
                pending["token"],
            )])
            pending["step"] = "plan_add_numbers"
            rows.append([readiness_button(
                "⬅️ Выбрать другую задачу",
                "pbulkback", service["id"], token_arg,
            )])
            back_text = None
            back_action = None
            back_arg = None
        if pending["selected"]:
            lines.append(
                "Выбраны номера: " + ", ".join(
                    str(index + 1) for index in pending["selected"]
                )
            )
        if notice:
            lines = [notice, ""] + lines
        period = schedule_plan.plan_period(shown, day, by_key)[1]
        lines.insert(0, f"✏️ {service_label(service)} › График › Изменить › {period}")
        if back_text is not None:
            rows.append([readiness_button(
                back_text, back_action, service["id"], back_arg,
            )])
        await _send_dialog(
            message, "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
            parse_mode=None,
        )

    async def show_plan_slot(
        message: Message, actor_id: int, service: dict, run: dict,
        plan: dict, day_index: int, task_index: int,
        notice: str | None = None, *, view: str = "main", page: int = 0,
    ) -> None:
        """Редактор назначений одной задачи с отдельным списком остальных."""
        registry = service_registry()
        day = plan["dates"][day_index]
        task = plan["tasks"][task_index]
        token = secrets.token_urlsafe(6)
        old_screen = (nav_state.get(actor_id) or {}).get("screen")
        pending = {
            "operation": "readiness_plan", "service_id": service["id"],
            "month": plan["month"], "day_index": day_index,
            "task_index": task_index, "day": day, "task": task["name"],
            "revision": schedule_plan.revision(plan), "keys": [],
            "step": "readiness_plan", "token": token, "slot_view": view,
            "slot_page": page,
        }
        pending_inputs[actor_id] = pending
        summary = await asyncio.to_thread(
            schedule_plan.plan_summary, registry, plan, run
        )
        if (
            pending_inputs.get(actor_id) is not pending
            or (nav_state.get(actor_id) or {}).get("screen") != old_screen
        ):
            return
        if not is_service_admin(actor_id, service["id"]):
            raise PermissionError("Недостаточно прав.")
        fresh = registry.get_schedule_plan(service["id"], plan["month"])
        if not plan_current(registry.get_readiness_run(service["id"], plan["month"]), fresh) or (
            schedule_plan.revision(fresh) != pending["revision"]
        ):
            pending_inputs.pop(actor_id, None)
            await _send_dialog(message, "⚠️ График изменился — откройте его заново.", parse_mode=None)
            return
        by_key = {person["key"]: person for person in summary.people}
        names = {key: display_name(person) for key, person in by_key.items()}
        stored = schedule_plan.slot_people(plan, day, task["name"])
        shown = schedule_plan.visible_schedule(registry, schedule_plan.draft_display(plan, summary.people))
        if task not in shown["tasks"]:
            pending_inputs.pop(actor_id, None)
            await show_plan_day(
                message, actor_id, service["id"], plan, day_index, names,
                notice="⚠️ Задача выключена. Выберите другую задачу." if shown["tasks"] else "",
            )
            return
        current = schedule_plan.slot_people(shown, day, task["name"])
        for key in current:
            names.setdefault(key, schedule_plan.assignment_name(key))
        free, quiet, rest = schedule_plan.candidates(
            plan, summary, day, task["name"], shown=shown,
        )
        keys = stored + free + quiet + rest
        pending["keys"] = keys
        pending["candidate_accounts"] = {p["key"]: p.get("telegram_id") for p in summary.people}
        need = task["needed"] if not task["max"] else f"{task['needed']}–{task['max']}"
        implicit = schedule_plan.implicit_plan(plan)
        task_day = task.get("day")
        if task_day is None:
            task_day = task.get("default_day")
        if task_day is None:
            task_day = 0
        period = schedule_plan.plan_period(shown, day, by_key)[1]
        title = f"✏️ {service_label(service)} › График › Изменить › {period}"
        if not implicit:
            title += f" › {task['name']}"
        lines = [
            title,
            f"Нужно: {need}.",
        ]
        if view == "main":
            lines.append("Сейчас:")
            assigned = [
                user_link(by_key.get(key, {}).get("telegram_id"), names[key])
                + schedule_plan.week_person_day(
                    shown, by_key.get(key) or {"key": key}, day, task["name"], task_day,
                )
                for key in current
            ]
            # The editor already identifies the task in its navigation title.
            lines.extend(schedule_plan.schedule_task_lines(
                task["name"], assigned, show_label=False,
                empty=readiness.phrase(registry.get_readiness_settings(service["id"]), "empty"),
            ))
            lines += ["", "Нажмите имя, чтобы назначить или убрать участника."]
        else:
            lines += ["", "Другие участники служения. Нажмите имя, чтобы назначить."]
        if notice:
            lines = [notice, ""] + lines
        buttons = []
        if view == "main":
            buttons.extend(
                readiness_button(
                    f"❌ {names.get(key, key)}"[:60], "prem", service["id"],
                    f"{token}.{index}",
                )
                for index, key in enumerate(current)
            )
        for group, mark in ((free, "✅"), (quiet, "⚪"), (rest, "👥")):
            for key in group:
                belongs = task["name"] in (by_key.get(key) or {}).get("tasks", ())
                if belongs != (view == "main"):
                    continue
                buttons.append(readiness_button(
                    f"{'⚠️' if belongs and group is rest else mark} {names.get(key, key)}"[:60],
                    "padd", service["id"],
                    f"{token}.{keys.index(key)}",
                ))
        if view == "main":
            for index, key in enumerate(current):
                own_day = (by_key.get(key) or {}).get("day_offset")
                if own_day is None or own_day == task_day:
                    continue
                weekday = schedule_plan.WEEKDAYS[
                    (date.fromisoformat(day).weekday() + own_day) % 7
                ]
                label = names.get(key, key)
                if len(label) > 48:
                    label = label[:47] + "…"
                buttons.append(readiness_button(
                    f"📅 {label} ({weekday})",
                    "pday", service["id"], f"{token}.{index}",
                ))
        if not buttons:
            lines.append("Подходящих участников нет.")
        page_count = max(1, (len(buttons) + 5) // 6)
        page = min(max(page, 0), page_count - 1)
        pending["slot_page"] = page
        visible = buttons[page * 6:(page + 1) * 6]
        rows = [visible[i:i + 2] for i in range(0, len(visible), 2)]
        if page_count > 1:
            lines.append(f"Страница {page + 1}/{page_count}")
            navigation = []
            if page:
                navigation.append(readiness_button(
                    "⬅️ Стр. " + str(page), "pslotpage", service["id"],
                    f"{token}.{page - 1}",
                ))
            if page + 1 < page_count:
                navigation.append(readiness_button(
                    "➡️ Стр. " + str(page + 2), "pslotpage", service["id"],
                    f"{token}.{page + 1}",
                ))
            rows.append(navigation)
        if view == "main":
            rows.append([
                readiness_button("👥 Другие участники", "pslotother", service["id"], token),
                readiness_button("➕ Из Telegram", "pnew", service["id"], token),
            ])
        if current and view == "main":
            rows.append([readiness_button(
                "🚫 Оставить пустым", "pclear", service["id"], token
            )])
        rows.append([
            (readiness_button("⬅️ К задаче", "pslotmain", service["id"], token)
             if view == "other" else
             readiness_button("⬅️ К датам", "pedit", service["id"],
                              plan["month"].replace("-", ""))
             if implicit else
             readiness_button("⬅️ К дате", "pdate", service["id"], plan_arg(plan, day_index))),
            readiness_button("❓ Справка", "pslothelp", service["id"], token),
        ])
        await _send_dialog(
            message, "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
            parse_mode=None,
        )

    class PlanEditorStale(Exception):
        pass

    def require_plan_editor(actor_id: int, pending: dict, token: str) -> None:
        if pending_inputs.get(actor_id) is not pending or pending.get("token") != token:
            raise PlanEditorStale

    async def change_slot(
        actor_id: int, service_id: str, key: str, pending: dict, action: str,
        person: str | None, token: str, new_member=None,
        *, picked_account: int | None = None,
    ) -> tuple:
        """Правка задачи даты (padd / prem / pclear) на свежем графике под
        блокировкой; → (опрос, график, № даты, № задачи, пояснение).
        new_member — данные новой привязки для записи вместе с назначением."""
        registry = service_registry()
        day_index, task_index = pending["day_index"], pending["task_index"]
        notice = None
        async with readiness.service_lock(service_id):
            require_plan_editor(actor_id, pending, token)
            # Свежий график: другой админ мог поправить его только что,
            # а опрос — быть перезапущен.
            run = registry.get_readiness_run(service_id, key)
            plan = registry.get_schedule_plan(service_id, key)
            if not plan_current(run, plan) or (
                schedule_plan.revision(plan) != pending.get("revision")
            ):
                raise ValueError("График изменился — откройте его заново.")
            day = pending["day"]
            task = next(
                (item for item in plan["tasks"]
                 if item["name"] == pending["task"]),
                None,
            )
            if day not in plan["dates"] or task is None:
                raise ValueError("График пересчитан — откройте его заново.")
            day_index = plan["dates"].index(day)
            task_index = plan["tasks"].index(task)
            slots = plan["slots"]
            people = slots.setdefault(day, {}).setdefault(task["name"], [])
            changed = False
            if new_member is not None:
                if task.get("dependency_mode") == "required":
                    raise ValueError("Выберите ответственного из участников смены.")
                limit = task["max"] or task["needed"]
                if limit > 1 and len(people) >= limit:
                    raise ValueError(
                        f"Мест нет ({limit}) — сначала уберите кого-нибудь."
                    )
                await asyncio.to_thread(
                    schedule_plan.plan_summary, registry, plan, run
                )
                require_plan_editor(actor_id, pending, token)
                latest = registry.get_schedule_plan(service_id, key)
                if not latest or schedule_plan.revision(latest) != pending["revision"]:
                    raise ValueError("График изменился — откройте его заново.")
                person = new_member["name"]
            if action == "pclear":
                changed = bool(people)
                people.clear()
                notice = "🚫 Задача оставлена пустой"
            elif person is None:
                notice = "⚠️ Экран устарел"
            elif action == "prem":
                if person in people:
                    people.remove(person)
                    changed = True
                notice = "✅ Убран(а) из задачи"
            elif person in people:
                notice = "ℹ️ Уже стоит на этой задаче"
            elif person in schedule_plan.busy_on(
                plan, day, task["name"],
                readiness.week_bundles(registry, service_id),
            ):
                notice = "⚠️ В этот день уже на другой задаче — одна задача в день"
            else:
                limit = task["max"] or task["needed"]
                replaced = None
                if len(people) >= limit and limit == 1:
                    replaced = people.pop()
                if len(people) >= limit:
                    notice = (
                        f"⚠️ Мест нет ({limit}) — сначала уберите кого-нибудь"
                    )
                else:
                    people.append(person)
                    changed = True
                    if new_member is None:
                        summary = await asyncio.to_thread(
                            schedule_plan.plan_summary, registry, plan, run
                        )
                        require_plan_editor(actor_id, pending, token)
            if changed:
                plan = registry.set_schedule_slots(
                    actor_id, service_id, key, slots, only_enabled_tasks=True,
                    expected_accounts=(
                        {person: picked_account} if picked_account is not None
                        else pending.get("candidate_accounts")
                    ),
                    new_members=[new_member] if new_member is not None else (),
                )
                if action == "padd":
                    if new_member is not None:
                        try:
                            summary = schedule_plan.plan_summary(registry, plan, run)
                        except sqlite3.Error:
                            debug.exception("Назначение сохранено, сводка недоступна")
                            return run, plan, day_index, task_index, f"✅ Поставлен(а): {person}"
                    names = {item["key"]: item["name"] for item in summary.people}
                    notes = schedule_plan.choice_notes(
                        plan, summary, person, day, task["name"]
                    )
                    notice = "\n".join(
                        [f"✅ Поставлен(а): {names.get(person, person)}"
                         + (f" вместо {names.get(replaced, schedule_plan.assignment_name(replaced))}"
                            if replaced else "")]
                        + notes
                    )
        return run, plan, day_index, task_index, notice

    async def reshow_plan_slot(
        message: Message, actor_id: int, notice: str | None = None,
    ) -> None:
        """Вернуться к экрану задачи даты после выбора в Telegram."""
        pending = pending_inputs.get(actor_id)
        if not pending or "service_id" not in pending or "month" not in pending:
            return
        screen = (nav_state.get(actor_id) or {}).get("screen")
        registry = service_registry()
        service = registry.get_service(pending.get("service_id", ""))
        run, plan = await load_plan(pending["service_id"], pending["month"])
        if (pending_inputs.get(actor_id) is not pending
                or (nav_state.get(actor_id) or {}).get("screen") != screen):
            return
        task = next(
            (item for item in (plan or {}).get("tasks", [])
             if item["name"] == pending.get("task")),
            None,
        )
        if service is None or not plan_current(run, plan) or task is None or (
            pending.get("day") not in plan["dates"]
        ):
            pending_inputs.pop(actor_id, None)
            await _send_dialog(
                message, "⚠️ График изменился — откройте его заново.",
                reply_markup=ReplyKeyboardRemove(), parse_mode=None,
            )
            return
        await show_plan_slot(
            message, actor_id, service, run, plan,
            plan["dates"].index(pending["day"]), plan["tasks"].index(task),
            notice,
        )

    async def on_plan_user_shared(message: Message, share: tuple) -> None:
        """«➕ Другой человек из Telegram»: в состав на задачу и в дату."""
        actor_id = message.from_user.id
        screen = (nav_state.get(actor_id) or {}).get("screen")

        def owns_screen():
            return (nav_state.get(actor_id) or {}).get("screen") == screen

        pending = pending_inputs.get(actor_id)
        if (
            pending is None
            or pending.get("operation") != "readiness_plan"
            or pending.get("step") != "plan_user"
            or pending.get("service_id") != share[2]
            or pending.get("share_request") != message.users_shared.request_id
        ):
            await _send_dialog(
                message, "Выбор пользователя устарел. Откройте график заново.",
                reply_markup=ReplyKeyboardRemove(), parse_mode=None,
            )
            return
        if pending.get("bulk_editor") and pending.get("stage") != "add":
            await _send_dialog(
                message, "Сначала выберите задачу для добавления.",
                reply_markup=ReplyKeyboardRemove(), parse_mode=None,
            )
            return
        token = pending["token"]
        pending["step"] = "readiness_plan"
        user = message.users_shared.users[0]
        username = (getattr(user, "username", None) or "").strip()
        name = " ".join(
            part for part in (
                getattr(user, "first_name", None), getattr(user, "last_name", None)
            ) if part
        ).strip() or (f"@{username}" if username else "")
        registry = service_registry()
        service_id = pending["service_id"]

        def person_key() -> str | None:
            return next(
                (
                    person["key"]
                    for person in registry.readiness_people(service_id)
                    if person["telegram_id"] == user.user_id
                ),
                pending.get("new_members", {}).get(user.user_id, {}).get("name"),
            )

        quick_saved = False
        try:
            key = person_key()
            if key is None:
                if not name:
                    raise ValueError(
                        "У пользователя нет имени в Telegram — добавьте его "
                        "через «👥 Команда»."
                    )
                # Имя из Telegram может совпасть с чужим в составе —
                # привязка ушла бы к однофамильцу.
                taken = {
                    person["name"]
                    for person in registry.readiness_people(service_id)
                } | {
                    member["name"]
                    for member in registry.list_service_members(service_id)
                } | {member["name"] for member in pending.get("new_members", {}).values()}
                name = name[:60]
                if name in taken:
                    unique = (
                        f"{name} (@{username})" if username
                        else f"{name} ({user.user_id})"
                    )
                    if unique in taken:
                        raise ValueError(
                            f"«{name}» уже есть в составе — добавьте через "
                            "«👥 Команда»."
                        )
                    name = unique

            new_member = {
                "name": name, "telegram_id": user.user_id, "username": username,
                "day": pending["day"], "task": pending["task"],
            } if key is None else None

            if pending.get("bulk_editor"):
                async with readiness.service_lock(service_id):
                    if pending_inputs.get(actor_id) is not pending:
                        await _send_dialog(
                            message,
                            "⚠️ Черновик отменён или заменён. "
                            "Пользователь не добавлен в график.",
                            reply_markup=ReplyKeyboardRemove(),
                            parse_mode=None,
                        )
                        return
                    run = registry.get_readiness_run(service_id, pending["month"])
                    plan = registry.get_schedule_plan(service_id, pending["month"])
                    if not plan_current(run, plan) or (
                        schedule_plan.revision(plan) != pending.get("revision")
                    ):
                        pending_inputs.pop(actor_id, None)
                        await show_plan(
                            message, registry.get_service(service_id), run, plan,
                            "⚠️ График изменился. Пользователь не добавлен; "
                            "откройте изменение заново.",
                        )
                        return
                    if pending.get("stage") != "add" or not pending.get("task"):
                        raise ValueError(
                            "Сначала выберите задачу для добавления."
                        )
                    day = pending["day"]
                    working = copy_plan_slots(pending["working_slots"])
                    task = next(
                        (item for item in plan["tasks"]
                         if item["name"] == pending["task"]),
                        None,
                    )
                    if task is None:
                        raise ValueError(
                            "Задача больше не найдена — откройте график заново."
                        )
                    if person_key() != key:
                        raise ValueError("Состав изменился — выберите участника заново.")
                    if task.get("requires_any") and working.get(day, {}).get(task["name"]):
                        raise ValueError("Ответственный уже назначен. Сначала уберите его с задачи.")
                    if task.get("dependency_mode") == "required" and not any(
                        key in working.get(day, {}).get(anchor, ()) for anchor in task["requires_any"]
                    ):
                        raise ValueError("Выберите ответственного из участников смены.")
                    if key in bulk_busy_people({**plan, "slots": working}, day, task["name"]):
                        raise ValueError(
                            "Этот участник уже назначен на выбранную неделю."
                        )
                    staged_member = pending.get("new_members", {}).get(user.user_id)
                    if new_member is not None:
                        key = new_member["name"]
                    elif (staged_member is None and task.get("requires_any")
                          and key not in pending.get("candidate_keys", [])):
                        raise ValueError("Выберите участника с допуском к этой задаче.")
                    if bulk_owner_conflict(plan, day, task["name"], key, user.user_id):
                        raise ValueError(bulk_owner_notice)
                    # A duty and its anchor can share a key. Never replace the
                    # account already selected for the other unsaved assignment.
                    accounts = pending["candidate_accounts"]
                    if key in bulk_staged_keys(plan, working, day) and accounts.get(key) != user.user_id:
                        raise ValueError("Состав изменился — выберите участника заново.")
                    accounts = {**accounts, key: user.user_id}
                    working.setdefault(day, {}).setdefault(
                        task["name"], []
                    ).append(key)
                    if pending.get("quick"):
                        plan = registry.set_schedule_slots(
                            actor_id, service_id, pending["month"], working, only_enabled_tasks=True,
                            expected_accounts=accounts,
                            validate_new_people=True,
                            new_members=[new_member] if new_member is not None else (),
                        )
                        quick_saved = True
                        pending_inputs.pop(actor_id, None)
                        names = {
                            person["key"]: person["name"]
                            for person in registry.readiness_people(service_id)
                        }
                        await show_plan_day(
                            message, actor_id, service_id, plan,
                            plan["dates"].index(day), names,
                        )
                        return
                    pending["working_slots"] = working
                    pending["candidate_accounts"] = accounts
                    if new_member is not None:
                        pending.setdefault("new_members", {})[user.user_id] = new_member
                    elif staged_member is not None:
                        if "tasks" not in staged_member:
                            staged_member["tasks"] = [staged_member.pop("task")]
                        staged_member["tasks"].append(task["name"])
                    pending["stage"] = "add"
                    pending["step"] = "plan_add_numbers"
                    pending["selected"] = []
                task_index = plan["tasks"].index(task)
                service = registry.get_service(service_id)
                if service is None:
                    raise ValueError(
                        "Служение больше не найдено — откройте график заново."
                    )
                await show_plan_bulk_editor(
                    message, actor_id, service, run, plan,
                    plan["dates"].index(pending["day"]), task_index,
                    pending=pending,
                    notice=f"✅ Добавлен(а): {name}",
                )
                return

            run, plan, _, _, notice = await change_slot(
                actor_id, service_id, pending["month"], pending, "padd", key,
                token,
                new_member=new_member, picked_account=user.user_id,
            )
        except PlanEditorStale:
            await message.answer(
                "⚠️ Этот экран уже устарел. Откройте график заново.",
                parse_mode=None,
            )
            return
        except (PermissionError, ValueError) as exc:
            if pending.get("bulk_editor"):
                if pending_inputs.get(actor_id) is not pending:
                    await _send_dialog(
                        message, _status_text(str(exc), "⚠️"),
                        reply_markup=ReplyKeyboardRemove(), parse_mode=None,
                    )
                    return
                run, plan = await load_plan(
                    pending["service_id"], pending["month"]
                )
                if pending_inputs.get(actor_id) is not pending:
                    return
                if (
                    not plan_current(run, plan)
                    or schedule_plan.revision(plan) != pending.get("revision")
                ):
                    pending_inputs.pop(actor_id, None)
                    await show_plan(
                        message, registry.get_service(service_id), run, plan,
                        "⚠️ График изменился — откройте изменение заново.",
                    )
                    return
                task_index = next(
                    (index for index, item in enumerate((plan or {}).get("tasks", []))
                     if item["name"] == pending.get("task")),
                    None,
                )
                service = registry.get_service(service_id)
                if (
                    plan and service and task_index is not None
                    and pending.get("day") in plan["dates"]
                ):
                    pending["step"] = "plan_add_numbers"
                    await show_plan_bulk_editor(
                        message, actor_id, service, run, plan,
                        plan["dates"].index(pending["day"]), task_index,
                        pending=pending, notice=_status_text(str(exc), "⚠️"),
                    )
                else:
                    await _send_dialog(
                        message, _status_text(str(exc), "⚠️"), parse_mode=None,
                    )
            else:
                await reshow_plan_slot(
                    message, actor_id, _status_text(str(exc), "⚠️")
                )
            return
        except sqlite3.Error:
            if quick_saved:
                debug.exception("Назначение сохранено, экран дня недоступен")
                if not owns_screen():
                    return
                await _send_dialog(
                    message, "✅ Назначение сохранено. Для просмотра откройте график заново.",
                    reply_markup=ReplyKeyboardRemove(), parse_mode=None, _dialog_guard=owns_screen,
                )
                return
            debug.exception("Не удалось добавить пользователя в график")
            if pending.get("bulk_editor"):
                if pending_inputs.get(actor_id) is not pending:
                    await _send_dialog(
                        message, "❌ Не удалось сохранить — попробуйте позже.",
                        reply_markup=ReplyKeyboardRemove(), parse_mode=None,
                    )
                    return
                run, plan = await load_plan(
                    pending["service_id"], pending["month"]
                )
                if pending_inputs.get(actor_id) is not pending:
                    return
                if (
                    not plan_current(run, plan)
                    or schedule_plan.revision(plan) != pending.get("revision")
                ):
                    pending_inputs.pop(actor_id, None)
                    await show_plan(
                        message, registry.get_service(service_id), run, plan,
                        "⚠️ График изменился — откройте изменение заново.",
                    )
                    return
                task_index = next(
                    (index for index, item in enumerate((plan or {}).get("tasks", []))
                     if item["name"] == pending.get("task")),
                    None,
                )
                service = registry.get_service(service_id)
                if (
                    plan and service and task_index is not None
                    and pending.get("day") in plan["dates"]
                ):
                    pending["step"] = "plan_add_numbers"
                    await show_plan_bulk_editor(
                        message, actor_id, service, run, plan,
                        plan["dates"].index(pending["day"]), task_index,
                        pending=pending,
                        notice="❌ Не удалось сохранить — попробуйте позже",
                    )
                else:
                    pending_inputs.pop(actor_id, None)
                    await _send_dialog(
                        message,
                        "⚠️ График изменился — откройте его заново.",
                        reply_markup=ReplyKeyboardRemove(),
                        parse_mode=None,
                    )
            else:
                await reshow_plan_slot(
                    message, actor_id, "❌ Не удалось сохранить — попробуйте позже"
                )
            return
        try:
            await reshow_plan_slot(message, actor_id, notice)
        except sqlite3.Error:
            debug.exception("Не удалось обновить экран задачи после выбора участника")
            if not owns_screen():
                return
            await _send_dialog(
                message, (notice or "Откройте график заново.") + "\nНе удалось обновить экран задачи.",
                reply_markup=ReplyKeyboardRemove(), parse_mode=None, _dialog_guard=owns_screen,
            )

    def owns_plan_screen(actor_id, owner) -> bool:
        return (
            pending_inputs.get(actor_id) is owner.pending
            and (nav_state.get(actor_id) or {}).get("screen") == owner.screen
        )

    async def on_plan_action(
        callback: CallbackQuery, action: str, service: dict, arg: str | None,
        actor_id: int, now: datetime, *, save_snapshot=None,
        save_pending=None, editor_pending=None, publication_owner=None, initial_guard=None,
    ) -> None:
        """Действия «📋 График» (этап 5.4–5.5)."""
        registry = service_registry()
        service_id = service["id"]
        if action in {"plan", "pok"}:
            pending = pending_inputs.get(actor_id) or {}
            if pending.get("operation") == "plan_warning":
                pending_inputs.pop(actor_id, None)
        if action in {
            "padd", "prem", "pclear", "pnew", "pday", "pdset",
            "pslotother", "pslotmain", "pslothelp", "pslotreturn", "pslotpage",
            "pbulkdel", "pbulkkeep", "pbulktask", "pbulkback",
            "pbulkadd", "pbulksave",
        }:
            pending = pending_inputs.get(actor_id) or {}
            key = plan_month((pending.get("month") or "").replace("-", ""), now)
        else:
            key = plan_month(arg, now)
        if key is None:
            await show_readiness(
                callback.message, service_id, "⚠️ Экран устарел — откройте график заново",
                owns_screen=initial_guard,
            )
            await _answer_callback(callback)
            return
        loader = getattr(context, "load_upcoming_service_events", None)
        if action == "pfree":
            await _answer_callback(callback, "⏳ Открываю график…")
            year, month = map(int, key.split("-"))
            async with readiness.service_lock(service_id):
                if not initial_guard():
                    return
                run = registry.get_readiness_run(service_id, key)
                plan = registry.get_schedule_plan(service_id, key)
                if plan_current(run, plan):
                    notice = "ℹ️ График уже составлен"
                elif run is not None and run["status"] != "skipped":
                    notice = (
                        "⚠️ Опрос этого месяца уже есть — график составляется "
                        "по его ответам"
                    )
                    plan = None
                elif plan is not None:
                    # Старый график без актуального опроса нельзя перезаписывать.
                    notice = "⚠️ График относится к прежнему опросу. Проверьте его перед пересчётом."
                    plan = None
                else:
                    try:
                        plan = await schedule_plan.build_draft(
                            registry, schedule_plan.free_run(service_id, year, month),
                            None, debug, can_save=initial_guard, expected_updated_at=None,
                            actor_id=actor_id,
                        )
                        notice = "🧮 График составлен без опроса — проверьте и утвердите"
                    except StaleDraftRefresh as error:
                        notice = f"⚠️ {error}"
                        run = registry.get_readiness_run(service_id, key)
                        plan = registry.get_schedule_plan(service_id, key)
                        if plan_current(run, plan):
                            notice += " Показана текущая версия."
                        else:
                            plan = None
            if not initial_guard():
                return
            if plan is not None:
                await show_plan(
                    callback.message, service, run, plan, notice,
                    owns_screen=initial_guard, on_stale=False,
                )
            elif run is not None and run["status"] != "skipped":
                await show_readiness_progress(
                    callback.message, service, run, notice, from_auto=True,
                    owns_screen=initial_guard,
                )
            else:
                await show_month_graph(
                    callback.message, actor_id, service_id, month=date(year, month, 1),
                    notice=notice,
                )
            return
        if action == "pprev":
            # Пока опрос идёт — каким получится график по текущим ответам
            # (общая логика); не сохраняется, утвердить — после завершения.
            await _answer_callback(callback, "⏳ Составляю…")
            run = registry.get_readiness_run(service_id, key)
            if run is None or run["status"] != "open":
                await show_readiness(
                    callback.message, service_id,
                    "⚠️ Опрос уже не идёт — откройте «📋 График»",
                )
                return
            plan, summary = await schedule_plan.prepare_draft(
                registry, run, loader, debug,
            )
            text = schedule_plan.plan_text(
                service_label(service), schedule_plan.visible_schedule(registry, plan), summary,
                context.timezone,
                **schedule_display_options(registry, service_id),
                status_override=(
                    "⏳ Предварительный — опрос идёт; окончательный "
                    "составится после завершения, тогда его можно "
                    "поправить и утвердить"
                ),
            )
            await _send_dialog(
                callback.message, text,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [readiness_button(
                        "🔄 Обновить", "pprev", service_id,
                        key.replace("-", ""),
                    )],
                    [readiness_button(
                        "⬅️ К опросу", "open", service_id,
                    )],
                ]),
                _dialog_keep_rows=True,
                _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
                parse_mode=None,
            )
            return
        if action in {"pok", "pokok", "phelp", "pview"}:
            # Справка, возврат из неё и устаревшие подтверждения не создают черновик.
            run = registry.get_readiness_run(service_id, key)
            plan = registry.get_schedule_plan(service_id, key)
        else:
            run, plan = await load_plan(service_id, key)
        if initial_guard is not None and not initial_guard():
            raise PlanEditorStale()
        if editor_pending is not None:
            if pending_inputs.get(actor_id) is not editor_pending or (
                action in {
                    "padd", "prem", "pclear", "pnew", "pday", "pdset",
                    "pslotother", "pslotmain", "pslothelp", "pslotreturn", "pslotpage",
                }
                and (arg or "").split(".")[0] != editor_pending.get("token")
            ):
                await answer_quietly(callback, "⚠️ Этот экран уже устарел.")
                return
        if not plan_current(run, plan):
            if action in {"phelp", "pview"} and graph_month(arg, now.date()):
                await show_month_graph(
                    callback.message, actor_id, service_id, month=date.fromisoformat(key + "-01"),
                    notice="⚠️ График изменился. Откройте его заново.",
                )
                await _answer_callback(callback)
                return
            if action == "pedit" and publication_owner.from_graph:
                await show_month_graph(
                    callback.message, actor_id, service_id, month=date.fromisoformat(key + "-01"),
                    notice="ℹ️ На этот месяц пока нет графика для редактирования.",
                )
                await _answer_callback(callback)
                return
            await show_readiness(
                callback.message, service_id,
                "⚠️ Графика пока нет: он появится, когда опрос будет "
                "завершён, или «🧮 Составить без опроса»",
                owns_screen=initial_guard,
            )
            await _answer_callback(callback)
            return
        parts = (arg or "").split(".")
        if action in {
            "precalc", "precalcok", "pdate", "pdayhelp", "ptask", "pslot", "pok", "pokok",
            "pbulkinit", "pquick", "pbulkdel", "pbulkkeep", "pbulktask", "pbulkback",
            "pbulkadd", "pbulksave",
        }:
            if len(parts) < 2 or parts[1] != schedule_plan.revision(plan):
                # Кнопка с прежней версией: график поправили, пересчитали или
                # опрос перезапустили — действие относилось бы к другому.
                if action in {
                    "pbulkdel", "pbulkkeep", "pbulktask", "pbulkback",
                    "pbulkadd", "pbulksave",
                }:
                    pending = pending_inputs.get(actor_id) or {}
                    token = parts[2] if len(parts) >= 3 else None
                    if (
                        pending.get("operation") != "readiness_plan"
                        or pending.get("service_id") != service_id
                        or pending.get("month") != key
                        or pending.get("token") != token
                    ):
                        await _answer_callback(
                            callback, "⚠️ Этот экран изменения уже устарел."
                        )
                        return
                    pending_inputs.pop(actor_id, None)
                await show_plan(
                    callback.message, service, run, plan,
                    "⚠️ График изменился — проверьте его и повторите",
                    owns_screen=initial_guard,
                )
                await _answer_callback(callback)
                return
            del parts[1]
        if action == "phelp":
            route = {"auto": "Авто", "poll": "Опрос", "excel": "Excel"}[
                schedule_plan.plan_source_mode(plan)
            ]
            selected = graph_month(key.replace("-", ""), now.date())
            if route == "Опрос":
                back = ("⬅️ К опросу — вернуться к опросу этого месяца." if selected else
                        "⬅️ К опросу — открыть раздел опросов.")
            else:
                back = ("⬅️ К графику — вернуться на основной экран этого месяца." if selected else
                        "⬅️ К графику — открыть график текущего месяца.")
            year, month = map(int, plan["month"].split("-"))
            await _send_dialog(
                callback.message,
                f"❓ {service_label(service)} › График › {route} › "
                f"{month_title(year, month)} › Справка\n\n"
                "«Авто» открывает график выбранного месяца без пересчёта. "
                "Если графика ещё нет, бот покажет опрос этого месяца или "
                "составит черновик без опроса.\n\n"
                "✏️ Изменить — вручную выбрать ответственных и дни; "
                "автоподбор не запускается.\n\n"
                "🔄 Пересчитать — заново распределить задачи по текущему "
                "составу, допускам и ограничениям. Для графика по опросу "
                "учитываются ответы; без опроса — доступность всех участников. "
                "Если есть ручные правки, бот попросит подтвердить их сброс.\n\n"
                "✅ Утвердить / Утвердить изменения — сохранить проверенный "
                "график как действующий. Отправку в чат можно подтвердить отдельно. "
                f"До утверждения правки не заменяют прежний утверждённый график.\n\n{back}",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [readiness_button("⬅️ К графику месяца", "pview", service_id,
                                      key.replace("-", ""))],
                ]),
                _dialog_guard=initial_guard,
                _dialog_keep_rows=True, _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
                parse_mode=None,
            )
        elif action in {"plan", "pview"}:
            await show_plan(callback.message, service, run, plan, owns_screen=initial_guard)
        elif action == "precalc" and plan["edited"]:
            month_arg = key.replace("-", "")
            year, month = map(int, key.split("-"))
            await _send_dialog(
                callback.message,
                f"🔄 Пересчитать график на {month_title(year, month)}?\n\nРучные правки "
                "сбросятся. Действующий график и сообщения в чате не изменятся.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [readiness_button(
                        "✅ Да, пересчитать", "precalcok", service_id,
                        plan_arg(plan),
                    )],
                    [readiness_button("⬅️ К графику", "plan", service_id, month_arg)],
                ]),
                _dialog_keep_rows=True,
                parse_mode=None,
            )
        elif action in {"precalc", "precalcok"}:
            await _answer_callback(callback, "⏳ Считаю…")
            rev = schedule_plan.revision(plan)
            notice = "🔄 График пересчитан по текущему составу и задачам"
            async with readiness.service_lock(service_id):
                # Под блокировкой: опрос мог быть перезапущен, а график —
                # поправлен другим админом после подтверждения.
                run = registry.get_readiness_run(service_id, key)
                plan = registry.get_schedule_plan(service_id, key)
                if not plan_current(run, plan) or (
                    schedule_plan.revision(plan) != rev
                ):
                    notice = "⚠️ График изменился — проверьте его и повторите"
                    if run is not None and run["status"] == "closed" and not plan_current(run, plan):
                        # Опрос перезапущен — показать график нового.
                        plan = await schedule_plan.ensure_plan(
                            registry, run, getattr(context, "load_upcoming_service_events", None), debug,
                        )
                else:
                    source = (run if run is not None and run["status"] == "closed"
                              else schedule_plan.plan_run(plan, run))
                    plan = await schedule_plan.build_draft(
                        registry, source, loader, debug, actor_id=actor_id,
                    )
            if not plan_current(run, plan):
                await show_readiness(callback.message, service_id, notice)
            else:
                await show_plan(callback.message, service, run, plan, notice)
            return
        elif action == "pedit":
            await show_plan_dates(callback.message, service, plan, actor_id, publication_owner)
        elif action == "pdayhelp" and len(parts) == 2 and parts[1].isdigit() and (
            int(parts[1]) < len(plan["dates"])
        ):
            day_index = int(parts[1])
            people = {p["key"]: p for p in registry.readiness_people(service_id)}
            shown = schedule_plan.visible_schedule(registry, schedule_plan.draft_display(plan, list(people.values())))
            period = schedule_plan.plan_period(shown, plan["dates"][day_index], people)[1]
            await _send_dialog(
                callback.message,
                f"❓ {service_label(service)} › График › Изменить › {period} › Справка\n\n"
                "Нажмите название задачи, чтобы изменить её участников отдельно.\n\n"
                "🗑 Удалить — введите номера назначений через запятую. "
                "У каждого назначения свой номер. Остальные задачи сохранятся.\n\n"
                "➕ Добавить — выберите задачу, затем номера участников. "
                "Уже назначенные участники не будут заменены.\n\n"
                "Изменения сохраняются в рабочем графике. Действующий "
                "график обновится после утверждения.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    readiness_button("⬅️ К дате", "pdate", service_id,
                                     plan_arg(plan, day_index)),
                ]]),
                _dialog_keep_rows=True, parse_mode=None,
            )
        elif action == "pdate" and len(parts) == 2 and parts[1].isdigit() and (
            int(parts[1]) < len(plan["dates"])
        ):
            names = {
                person["key"]: person["name"]
                for person in registry.readiness_people(service_id)
            }
            await show_plan_day(
                callback.message, actor_id, service_id, plan, int(parts[1]), names,
                owner=publication_owner,
            )
        elif action == "ptask" and len(parts) == 3 and all(
            part.isdigit() for part in parts[1:]
        ) and int(parts[1]) < len(plan["dates"]) and (
            int(parts[2]) < len(plan["tasks"])
        ):
            await show_plan_slot(
                callback.message, actor_id, service, run, plan,
                int(parts[1]), int(parts[2]),
            )
        elif action == "pslot" and len(parts) == 3 and all(
            part.isdigit() for part in parts[1:]
        ) and int(parts[1]) < len(plan["dates"]) and (
            int(parts[2]) < len(plan["tasks"])
        ):
            await show_plan_slot(
                callback.message, actor_id, service, run, plan,
                int(parts[1]), int(parts[2]),
            )
        elif action == "pbulkinit" and len(parts) == 2 and (
            parts[1].isdigit() and int(parts[1]) < len(plan["dates"])
        ):
            await show_plan_bulk_editor(
                callback.message, actor_id, service, run, plan,
                int(parts[1]), None,
            )
        elif action == "pquick" and len(parts) == 3 and (
            parts[1].isdigit() and int(parts[1]) < len(plan["dates"])
            and parts[2] in {"remove", "add"}
        ):
            await show_plan_bulk_editor(
                callback.message, actor_id, service, run, plan,
                int(parts[1]), None, quick_stage=parts[2],
            )
        elif action in {
            "pbulkdel", "pbulkkeep", "pbulktask", "pbulkback",
            "pbulkadd", "pbulksave",
        }:
            pending = pending_inputs.get(actor_id) or {}
            token = parts[1] if len(parts) >= 2 else None
            if (
                pending.get("operation") != "readiness_plan"
                or pending.get("service_id") != service_id
                or pending.get("month") != key
                or pending.get("token") != token
            ):
                await _answer_callback(
                    callback, "⚠️ Этот экран изменения уже устарел."
                )
                return
            if pending.get("revision") != schedule_plan.revision(plan):
                if pending_inputs.get(actor_id) is pending:
                    pending_inputs.pop(actor_id, None)
                await show_plan(
                    callback.message, service, run, plan,
                    "⚠️ График изменился — проверьте его и откройте изменение снова.",
                )
                return
            day = pending["day"]
            task_index = next(
                (index for index, item in enumerate(plan["tasks"])
                 if item["name"] == pending["task"]),
                None,
            )
            if day not in plan["dates"]:
                pending_inputs.pop(actor_id, None)
                raise ValueError("График изменился — откройте его заново.")
            day_index = plan["dates"].index(day)
            notice = None
            if action == "pbulkdel":
                if pending.get("stage") != "remove":
                    notice = "⚠️ Выбор уже изменился — удаление не выполнено."
                elif not pending["selected"]:
                    notice = "⚠️ Сначала введите номера назначений для удаления."
                else:
                    remove_plan_assignments(
                        pending["working_slots"][day],
                        [pending["day_assignments"][index] for index in pending["selected"]],
                        pending.get("new_members"),
                    )
                    pending["stage"] = "task"
                    pending["selected"] = []
                    pending["selected_keys"] = []
            elif action == "pbulkkeep":
                if pending.get("stage") != "remove":
                    notice = "⚠️ Этот шаг уже пройден."
                else:
                    pending["stage"] = "task"
                    pending["selected"] = []
                    pending["selected_keys"] = []
            elif action == "pbulktask":
                task_position = (
                    int(parts[2])
                    if len(parts) == 3 and parts[2].isdigit() else -1
                )
                if pending.get("stage") != "task":
                    notice = "⚠️ Сначала завершите выбор участников дня."
                elif not 0 <= task_position < len(plan["tasks"]):
                    notice = "⚠️ Такой задачи больше нет — выберите заново."
                else:
                    pending["task"] = plan["tasks"][task_position]["name"]
                    pending["stage"] = "add"
                    pending["selected"] = []
                    pending["selected_keys"] = []
            elif action == "pbulkback":
                if pending.get("stage") == "add":
                    pending["stage"] = "task"
                    pending["task"] = None
                elif pending.get("stage") == "task":
                    pending["stage"] = "remove"
                else:
                    notice = "⚠️ Вернуться на предыдущий шаг нельзя."
                pending["selected"] = []
                pending["selected_keys"] = []
            elif action == "pbulkadd":
                if pending.get("stage") != "add":
                    notice = "⚠️ Сначала выберите задачу для добавления."
                elif task_index is None:
                    notice = "⚠️ Задача больше не найдена — выберите заново."
                elif not pending["selected"]:
                    notice = "⚠️ Сначала введите номера участников для добавления."
                else:
                    candidates = pending.get("candidate_keys", [])
                    selected = pending.get("selected_keys", [])
                    if not selected or any(
                        person not in candidates for person in selected
                    ):
                        notice = (
                            "⚠️ Список участников изменился. Выберите номера "
                            "заново."
                        )
                        pending["selected"] = []
                        pending["selected_keys"] = []
                    elif any(
                        bulk_owner_conflict(plan, day, pending["task"], person,
                                            pending["candidate_accounts"][person])
                        for person in selected
                    ):
                        notice = "⚠️ " + bulk_owner_notice
                        pending["selected"] = []
                        pending["selected_keys"] = []
                    else:
                        target = pending["working_slots"].setdefault(day, {}).setdefault(
                            pending["task"], []
                        )
                        target.extend(
                            person for person in selected if person not in target
                        )
                        pending["selected"] = []
                        pending["selected_keys"] = []
            elif action == "pbulksave":
                if pending is not save_pending:
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                if pending.get("stage") not in {"task", "add"}:
                    await _answer_callback(
                        callback, "⚠️ Сначала завершите выбор участников."
                    )
                    return
                async with readiness.service_lock(service_id):
                    if pending_inputs.get(actor_id) is not pending:
                        fresh_run = registry.get_readiness_run(service_id, key)
                        fresh_plan = registry.get_schedule_plan(service_id, key)
                        await show_plan(
                            callback.message, service, fresh_run, fresh_plan,
                            "⚠️ Этот черновик отменён или заменён — "
                            "изменения не сохранены.",
                        )
                        await _answer_callback(callback)
                        return
                    fresh_run = registry.get_readiness_run(service_id, key)
                    fresh_plan = registry.get_schedule_plan(service_id, key)
                    if not plan_current(fresh_run, fresh_plan) or (
                        schedule_plan.revision(fresh_plan) != pending["revision"]
                    ):
                        pending_inputs.pop(actor_id, None)
                        await show_plan(
                            callback.message, service, fresh_run, fresh_plan,
                            "⚠️ График изменился — изменения не сохранены.",
                        )
                        await _answer_callback(callback)
                        return
                    if pending["working_slots"] != save_snapshot:
                        task_index = next(
                            (index for index, item in enumerate(fresh_plan["tasks"])
                             if item["name"] == pending.get("task")),
                            None,
                        )
                        await show_plan_bulk_editor(
                            callback.message, actor_id, service, fresh_run,
                            fresh_plan,
                            day_index, task_index, pending=pending,
                            notice="⚠️ Черновик изменился после нажатия. "
                                   "Проверьте его и сохраните ещё раз.",
                        )
                        await _answer_callback(callback)
                        return
                    if pending["working_slots"] != fresh_plan["slots"]:
                        plan = registry.set_schedule_slots(
                            actor_id, service_id, key, pending["working_slots"], only_enabled_tasks=True,
                            expected_accounts=pending.get("candidate_accounts"),
                            validate_new_people=True,
                            new_members=list(pending.get("new_members", {}).values()),
                        )
                    else:
                        plan = fresh_plan
                    run = fresh_run
                pending_inputs.pop(actor_id, None)
                names = {
                    person["key"]: person["name"]
                    for person in registry.readiness_people(service_id)
                }
                await show_plan_day(
                    callback.message, actor_id, service_id, plan, day_index, names
                )
                await _answer_callback(callback)
                return
            await show_plan_bulk_editor(
                callback.message, actor_id, service, run, plan, day_index,
                task_index, pending=pending, notice=notice,
            )
            await _answer_callback(callback)
            return
        elif action in {"pslotother", "pslotmain", "pslothelp", "pslotreturn", "pslotpage"}:
            pending = pending_inputs[actor_id]
            if pending.get("revision") != schedule_plan.revision(plan):
                raise ValueError("График изменился — откройте его заново.")
            day = pending["day"]
            task_index = next(
                (i for i, task in enumerate(plan["tasks"])
                 if task["name"] == pending["task"]), None,
            )
            if day not in plan["dates"] or task_index is None:
                raise ValueError("График изменился — откройте его заново.")
            if action == "pslothelp":
                await _send_dialog(
                    callback.message,
                    f"❓ {service_label(service)} › График › "
                    f"{date.fromisoformat(day):%d.%m} › {pending['task']} › Справка\n\n"
                    "❌ Имя — убрать назначенного; ✅ имя — назначить участника. "
                    "⚪ — не ответил на опрос, ⚠️ — не отметил дату.\n\n"
                    "👥 Другие участники — выбрать человека, не приписанного "
                    "к задаче. При назначении бот покажет предупреждение. "
                    "Занятые на несовместимой задаче не предлагаются.\n\n"
                    "Если место одно, новый участник заменит назначенного. "
                    "Если мест несколько и все заняты, сначала уберите кого-то.\n\n"
                    "📅 Имя (день) — изменить день только этой задачи на "
                    "выбранную неделю, не меняя постоянный «Свой день».\n\n"
                    "Правки сохраняются в рабочем графике и вступят в силу "
                    "после утверждения.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        readiness_button("⬅️ К задаче", "pslotreturn", service_id, pending["token"]),
                    ]]),
                    _dialog_keep_rows=True, parse_mode=None,
                )
            else:
                view = (
                    "other" if action == "pslotother" else
                    "main" if action == "pslotmain" else pending.get("slot_view", "main")
                )
                page = pending.get("slot_page", 0) if action == "pslotreturn" else 0
                if action == "pslotpage":
                    if len(parts) != 2 or not parts[1].isdigit():
                        raise ValueError("Страница устарела — откройте задачу заново.")
                    page = int(parts[1])
                await show_plan_slot(
                    callback.message, actor_id, service, run, plan,
                    plan["dates"].index(day), task_index, view=view, page=page,
                )
        elif action == "pday":
            # День только на эту дату для поставленного человека.
            pending = pending_inputs[actor_id]
            index = int(parts[-1]) if parts[-1].isdigit() else -1
            if not 0 <= index < len(pending["keys"]):
                raise ValueError("Экран устарел — откройте график заново.")
            if pending.get("revision") != schedule_plan.revision(plan) or (
                pending["keys"][index] not in schedule_plan.slot_people(
                    plan, pending["day"], pending["task"],
                )
            ):
                raise ValueError("График изменился — откройте его заново.")
            people = {
                person["key"]: person
                for person in registry.readiness_people(service_id)
            }
            token = pending["token"]
            buttons = [
                readiness_button(
                    f"📅 {member_day_label(offset)}", "pdset", service_id,
                    f"{token}.{index}.{offset}",
                )
                for offset in MEMBER_DAYS
            ]
            rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
            rows.append([readiness_button(
                "↩️ Как обычно", "pdset", service_id, f"{token}.{index}.n"
            )])
            rows.append([readiness_button(
                "⬅️ К задаче", "pdset", service_id, f"{token}.{index}.back"
            )])
            shown = schedule_plan.draft_display(plan, list(people.values()))
            key_person = schedule_plan.slot_people(shown, pending["day"], pending["task"])[index]
            person = people.get(key_person)
            person_name = (
                user_link(person.get("telegram_id"), display_name(person))
                if person else schedule_plan.assignment_name(key_person)
            )
            await _send_dialog(
                callback.message,
                f"📅 {service_label(service)} › График › "
                f"{date.fromisoformat(pending['day']):%d.%m} › {pending['task']}\n\n"
                f"{person_name}: в какой день выполнить "
                "эту задачу на выбранной неделе? Другие задачи и постоянный "
                "«Свой день» не изменятся. «Как обычно» вернёт день задачи, "
                "а если он не задан — свой день участника или день служения.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                _dialog_keep_rows=True,
                _dialog_keyboard_limit=sum(len(row) for row in rows),
                parse_mode=None,
            )
        elif action == "pdset":
            pending = pending_inputs[actor_id]
            _, index_text, value = (arg or "..").split(".", 2)
            index = int(index_text) if index_text.isdigit() else -1
            if not 0 <= index < len(pending["keys"]):
                raise ValueError("Экран устарел — откройте график заново.")
            notice = None
            if value != "back":
                offset = None if value == "n" else int(value)
                async with readiness.service_lock(service_id):
                    require_plan_editor(actor_id, pending, parts[0])
                    run = registry.get_readiness_run(service_id, key)
                    plan = registry.get_schedule_plan(service_id, key)
                    if not plan_current(run, plan) or (
                        schedule_plan.revision(plan) != pending.get("revision")
                    ):
                        raise ValueError(
                            "График изменился — откройте его заново."
                        )
                    plan = registry.set_schedule_day(
                        actor_id, service_id, key, pending["day"],
                        pending["keys"][index], offset, task=pending["task"], only_enabled_tasks=True,
                    )
                notice = "✅ День на эту дату: " + (
                    member_day_label(offset) if offset is not None
                    else "как обычно"
                )
            task_index = next(
                (i for i, task in enumerate(plan["tasks"])
                 if task["name"] == pending["task"]),
                None,
            )
            if task_index is None or pending["day"] not in plan["dates"]:
                raise ValueError("График изменился — откройте его заново.")
            await show_plan_slot(
                callback.message, actor_id, service, run, plan,
                plan["dates"].index(pending["day"]), task_index, notice,
            )
        elif action == "pnew":
            pending = pending_inputs[actor_id]
            pending["step"] = "plan_user"
            for request_id, share in list(pending_shares.items()):
                if share[0] == actor_id:
                    pending_shares.pop(request_id, None)
            request_id = new_share_request_id()
            pending_shares[request_id] = (
                actor_id, "plan_user", service_id, None, None
            )
            pending["share_request"] = request_id
            day = date.fromisoformat(pending["day"])
            await _send_dialog(
                callback.message,
                f"➕ {day:%d.%m} · «{pending['task']}»: нажмите кнопку и "
                "выберите пользователя Telegram. Он добавится в состав "
                "служения на эту задачу и встанет в эту дату. "
                f"«{CONTACT_BACK_TEXT}» — вернуться к выбору.",
                reply_markup=ReplyKeyboardMarkup(
                    keyboard=[
                        [KeyboardButton(
                            text="Выбрать пользователя",
                            request_users=KeyboardButtonRequestUsers(
                                request_id=request_id,
                                user_is_bot=False,
                                max_quantity=1,
                                request_name=True,
                                request_username=True,
                            ),
                        )],
                        [KeyboardButton(text=CONTACT_BACK_TEXT)],
                    ],
                    resize_keyboard=True,
                    one_time_keyboard=True,
                ),
                parse_mode=None,
            )
        elif action in {"padd", "prem", "pclear"}:
            pending = pending_inputs[actor_id]
            index = int(parts[-1]) if parts[-1].isdigit() else -1
            person = (
                pending["keys"][index]
                if 0 <= index < len(pending["keys"]) else None
            )
            run, plan, day_index, task_index, notice = await change_slot(
                actor_id, service_id, key, pending, action, person, parts[0]
            )
            await show_plan_slot(
                callback.message, actor_id, service, run, plan,
                day_index, task_index, notice,
            )
        elif action == "pok":
            month_arg = key.replace("-", "")
            year, month = map(int, key.split("-"))
            token = secrets.token_hex(4)
            pending = {
                "operation": "plan_warning", "service_id": service_id, "month": key,
                "revision": schedule_plan.revision(plan), "token": token,
                "version": plan_version(plan), "replacements": registry.schedule_replacement_version(service_id),
            }
            if plan.get("editor_draft"):
                editor = await asyncio.to_thread(
                    schedule_editor.execute, registry, actor_id, service_id, key, {"action": "load"},
                )
                if not initial_guard() or not is_service_admin(actor_id, service_id):
                    raise PlanEditorStale
                if editor["errors"]:
                    await show_plan(
                        callback.message, service, run, plan,
                        "⚠️ Исправьте ошибки перед утверждением.\n" + "\n".join(editor["errors"]),
                        owns_screen=initial_guard,
                    )
                    await _answer_callback(callback)
                    return
                pending.update(editor_version=editor["version"], editor_warnings=editor["warnings"])
            pending_inputs[actor_id] = publication_owner.pending = pending
            what = "изменения графика" if plan.get("approved") is not None else "график"
            lines = [
                f"✅ Утвердить {what} {service_label(service)} на {month_title(year, month)}?", "",
                *approval_details(registry, service, plan, plan),
            ]
            rows = [
                [readiness_button("✅ Утвердить", "pokok", service_id, plan_arg(plan, token))],
                [readiness_button("⬅️ К графику", "plan", service_id, month_arg)],
            ]
            problems = schedule_plan.gaps(plan)
            if problems:
                lines += ["", f"Не закрыто мест: {len(problems)}"] + problems[:10]
            loader = getattr(context, "load_upcoming_service_events", None)
            if loader is not None and plan["approved"] is None:
                try:
                    events = await loader(
                        since=date(year, month, 1),
                        until=month_end(year, month),
                    )
                    if schedule_plan.excel_filled(events, service_id, year, month):
                        lines += ["", (
                            f"📋 На {month_title(year, month)} график в Excel "
                            "уже есть — утвердить план всё равно?"
                        )]
                except Exception:  # noqa: BLE001
                    debug.info("Excel для сверки не загружен", exc_info=True)
            await _send_dialog(
                callback.message, "\n".join(lines),
                _dialog_guard=lambda: initial_guard() and is_service_admin(actor_id, service_id),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                _dialog_keep_rows=True,
                _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
                parse_mode=None,
            )
        elif action == "pokok":
            def owns_screen():
                return owns_plan_screen(actor_id, publication_owner)

            await _answer_callback(callback, "⏳ Проверяю график…")
            rev = schedule_plan.revision(plan)
            approved = None
            attempted = False
            async with readiness.service_lock(service_id):
                run = registry.get_readiness_run(service_id, key)
                plan = registry.get_schedule_plan(service_id, key)
                if not plan_current(run, plan) or (
                    schedule_plan.revision(plan) != rev
                ):
                    # Подтверждали другой график — утвердить без проверки
                    # нельзя.
                    notice = "⚠️ График изменился — проверьте его и утвердите снова"
                elif plan["approved"] is not None and not plan["draft_changed"]:
                    notice = "ℹ️ Изменений нет — график уже утверждён"
                else:
                    try:
                        pending = publication_owner.pending or {}
                        warning_token = parts[1] if len(parts) == 2 else None
                        valid_token = (
                            warning_token is not None
                            and pending.get("operation") == "plan_warning"
                            and pending.get("service_id") == service_id
                            and pending.get("month") == key
                            and pending.get("revision") == rev
                            and pending.get("token") == warning_token
                            and pending.get("version") == plan_version(plan)
                        )
                        if not valid_token:
                            raise ValueError("Экран устарел — проверьте график заново.")
                        if not owns_screen():
                            return
                        service = registry.get_service(service_id)
                        # Recheck the same draft shown in the editor. Its stored
                        # keys still identify the revision behind the button.
                        checked_plan = (
                            schedule_editor._draft_view(plan, registry.readiness_people(service_id))
                            if plan.get("editor_draft") else plan
                        )
                        warnings = registry.task_assignment_warnings(
                            service_id, checked_plan["slots"], complete=True, month=key,
                            days=checked_plan.get("days"), editor_override=bool(plan.get("editor_draft")),
                        )
                        together = together_approval.check_plan(registry, checked_plan)
                        acknowledged = warnings if (
                            pending.get("warnings") == warnings
                            and pending.get("together_warnings") == together.warnings
                            and pending.get("together_revisions") == together.revisions
                        ) else None
                        # The editor's list includes dependency checks and replaces raw roster
                        # keys with display names before showing the administrator.
                        all_warnings = list(dict.fromkeys([
                            *pending.get("editor_warnings", warnings), *together.warnings,
                        ]))
                        if all_warnings and acknowledged is None:
                            token = secrets.token_hex(4)
                            publication_owner.pending = {
                                **pending, "token": token, "warnings": warnings,
                                "together_warnings": together.warnings,
                                "together_revisions": together.revisions,
                            }
                            pending_inputs[actor_id] = publication_owner.pending
                            await _send_dialog(
                                callback.message,
                                f"⚠️ {service_label(service)} › График › {month_title(*map(int, key.split('-')))} › Утверждение\n\n"
                                "График требует внимания\n\n"
                                + "\n\n".join(all_warnings)
                                + "\n\nОтветственные не будут удалены или заменены. "
                                "График можно утвердить как есть, приняв эти "
                                "предупреждения, или вернуться и исправить его.",
                                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                                    [readiness_button(
                                        ("⚠️ Утвердить с расхождением" if together.warnings
                                         else "⚠️ Утвердить с предупреждениями"), "pokok",
                                        service_id, plan_arg(plan, token),
                                    )],
                                    [readiness_button(
                                        "⬅️ К графику", "plan", service_id,
                                        key.replace("-", ""),
                                    )],
                                ]),
                                _dialog_guard=lambda: owns_screen() and is_service_admin(actor_id, service_id),
                                _dialog_keep_rows=True,
                                _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
                                parse_mode=None,
                            )
                            return
                        if not is_service_admin(actor_id, service_id):
                            raise PermissionError("Недостаточно прав.")
                        if not owns_screen():
                            return
                        pending_inputs.pop(actor_id, None)
                        publication_owner.pending = None
                        attempted = True
                        approved = registry.approve_schedule_without_publication(
                            actor_id, service_id, key, expected_version=pending["version"],
                            acknowledged_warnings=acknowledged, expected_together=together.revisions,
                            expected_replacements=pending["replacements"],
                            expected_editor_version=pending.get("editor_version"),
                            editor_warnings=pending.get("editor_warnings"),
                        )
                    except StaleTogetherConfirmation:
                        notice = (
                            "⚠️ Утверждение отменено: связанные даты изменились. "
                            "Проверьте график и предупреждения заново."
                        )
                    except (ValueError, PermissionError) as exc:
                        notice = f"⚠️ {exc}"
                    except Exception:  # noqa: BLE001
                        debug.exception("Не удалось утвердить график")
                        notice = "❌ Не удалось утвердить график. Откройте график заново."
                    else:
                        notice = "✅ График утверждён. В чат ничего не отправлено."
                        if approved.get("approval_warnings"):
                            notice += "\n⚠️ Предупреждения сохранены вместе с графиком."

            def can_read_result():
                try:
                    return is_service_admin(actor_id, service_id)
                except Exception:  # noqa: BLE001
                    debug.exception("Не удалось проверить доступ к итогу утверждения")
                    return False

            def can_show_result():
                return owns_screen() and can_read_result()

            fallback_started = False

            async def send_result_without_screen():
                nonlocal fallback_started
                fallback_started = True
                # Во время подготовки экрана могли отозвать права. Уведомление
                # может содержать сведения об участниках служения.
                allowed = True

                async def send_part(chat_id, text, **kwargs):
                    nonlocal allowed
                    allowed = allowed and can_read_result()
                    if allowed:
                        return await callback.message.answer(text, **kwargs)

                try:
                    if visible_units(notice) > TELEGRAM_TEXT_LIMIT:
                        await send_telegram_screen(send_part, actor_id, notice, limit=TELEGRAM_TEXT_LIMIT)
                    else:
                        await send_part(actor_id, notice, parse_mode=None)
                    if not allowed:
                        if attempted:
                            await _notify_admin(
                                context.bot, context.admin_id,
                                f"{service_label(service) if service else service_id} › График › {key}\n\n{notice}",
                                debug,
                            )
                        await callback.message.answer("❌ Недостаточно прав.", parse_mode=None)
                except Exception:  # noqa: BLE001
                    if not attempted:
                        raise
                    debug.exception("Не удалось отправить итог утверждения без экрана")

            def month_snapshot(month):
                return (
                    registry.get_readiness_run(service_id, month),
                    registry.get_schedule_plan(service_id, month),
                )

            async def result_snapshot():
                # После утверждения нужен текущий график, без создания нового.
                async with readiness.service_lock(service_id):
                    return registry.get_service(service_id), *month_snapshot(key)

            def result_is_current():
                # После навигации и между частями экрана проверяем и утверждённую
                # копию, даже если версия кнопок черновика не изменилась.
                return can_show_result() and all(
                    month_snapshot(month) == saved for month, saved in months.items()
                )

            if not can_show_result():
                await send_result_without_screen()
                return
            try:
                service, run, plan = await result_snapshot()
                for _ in range(2):
                    if not can_show_result():
                        break
                    months = {key: (run, plan)}
                    if service is None or not plan_current(run, plan):
                        # Экран опроса показывает графики текущего и следующего месяцев.
                        if service is not None:
                            for year, number in excel_months():
                                month = f"{year:04d}-{number:02d}"
                                if month != key:
                                    months[month] = month_snapshot(month)
                        await show_readiness(
                            callback.message, service_id, notice,
                            owns_screen=result_is_current, on_stale=send_result_without_screen,
                        )
                        return
                    if approved is not None and plan == approved:
                        question, rows = offer_publication(service, plan)
                        rows += editor_rows(callback.message, service_id, key)
                        rows.append([readiness_button("⬅️ К графику", "month", service_id,
                                                      f"{key.replace('-', '')}.0")])
                        await _send_dialog(
                            callback.message,
                            f"{service_label(service)} › График › {month_title(*map(int, key.split('-')))}"
                            + "\n\n" + notice + "\n\n" + "\n".join(question),
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                            _dialog_guard=result_is_current, _dialog_fallback=send_result_without_screen,
                            _dialog_keep_rows=True, _dialog_add_button_icons=False,
                        )
                        return
                    summary = await plan_screen_summary(registry, plan, run)
                    fresh = await result_snapshot()
                    if fresh != (service, run, plan):
                        # Один повтор при правке во время расчёта, затем только итог.
                        service, run, plan = fresh
                        continue
                    await show_plan(
                        callback.message, service, run, plan, notice,
                        owns_screen=result_is_current, on_stale=send_result_without_screen, summary=summary,
                    )
                    return
            except Exception as exc:  # noqa: BLE001
                # До попытки утверждения прежнее восстановление меню остаётся
                # в on_readiness, например при сбое показа предупреждения.
                if not attempted and not isinstance(exc, (sqlite3.Error, ValueError)):
                    raise
                debug.exception("Не удалось показать график после утверждения")
            # Очистка частей экрана могла завершиться ошибкой уже после отправки итога.
            if not fallback_started:
                await send_result_without_screen()
            return
        else:
            await show_plan(callback.message, service, run, plan, "⚠️ Экран устарел")
        await _answer_callback(callback)

    async def show_own_days(
        message: Message, actor_id: int, service_id: str,
        notice: str | None = None,
    ) -> None:
        """«📅 Свой день» из раздела «📅 График»: у кого служение в другой
        день недели, чем у всех."""
        registry = service_registry()
        members = registry.list_service_members(service_id)
        usual = DAY_WINDOWS.get(
            schedule_plan.window_of(registry, service_id), "свои дни"
        )
        token = secrets.token_urlsafe(6)
        pending_inputs[actor_id] = {
            "operation": "readiness_own",
            "service_id": service_id,
            "names": [member["name"] for member in members],
            "step": "readiness_own",
            "token": token,
        }
        lines = [
            "📅 Свой день",
            "",
            f"Дни служения для всех: {usual}. Выберите человека, который "
            "служит в другой день недели (каждую неделю). Для одной недели — "
            "в правке графика: «📅 Имя — день».",
        ]
        if not members:
            lines.append("⚪ В составе пока никого нет.")
        if notice:
            lines = [notice, ""] + lines
        rows = [
            [readiness_button(
                f"📅 {member['name']} — "
                + (
                    member_day_label(member["day_offset"])
                    if member["day_offset"] is not None else usual
                ),
                "ownp", service_id, f"{token}.{index}",
            )]
            for index, member in enumerate(members)
        ]
        for row in rows:
            row[0].text = row[0].text[:60]
        rows.append([readiness_button("⬅️ К опросу", "open", service_id)])
        await _send_dialog(
            message, "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keyboard_limit=8,
            parse_mode=None,
        )

    async def show_readiness_choice(
        message: Message, service_id: str, title: str,
        options: list[tuple[str, str]], action: str, current: str,
    ) -> None:
        buttons = [
            readiness_button(
                f"{'✅' if value == current else '🕒'} {label}",
                action, service_id, value,
            )
            for label, value in options
        ]
        rows = [buttons[index:index + 3] for index in range(0, len(buttons), 3)]
        rows.append([readiness_button("⬅️ К опросу", "open", service_id)])
        await _send_dialog(
            message, title,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keyboard_limit=sum(len(row) for row in rows),
            _dialog_keep_rows=True,
            parse_mode=None,
        )

    def current_refreshed_card(callback, service_id):
        return refreshed_card_ids.get(callback.from_user.id, {}).get(service_id) == callback.message.message_id

    @admin_router.callback_query(F.data.startswith(("rdy:", "hr:")))
    async def on_readiness(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback)
            return
        parts = callback.data.split(":")
        if len(parts) not in {3, 4}:
            await _answer_callback(callback, "⚠️ Меню устарело.")
            return
        _, action, service_id, *rest = parts
        if parts[0] == "hr" and (action != "month" or not current_refreshed_card(callback, service_id)):
            await _answer_callback(callback, "⚠️ Карточка устарела. Откройте /services.")
            return
        arg = rest[0] if rest else None
        actor_id = callback.from_user.id
        publication_owner = SimpleNamespace(
            pending=pending_inputs.get(actor_id),
            screen=(nav_state.get(actor_id) or {}).get("screen"),
        ) if action in {"pokok", "pxfer"} else None
        publication_guard = (
            lambda: owns_plan_screen(actor_id, publication_owner)
        ) if publication_owner is not None else None
        registry = service_registry()
        try:
            text_action = action in {"texts", "phr", "tpl", "tplprev", "tplreset", "tpledit"}
            if registry is not None and (text_action or action in {"month", "open"}) and service_id.startswith("!"):
                matches = [
                    item["id"] for item in registry.list_services()
                    if text_service_ref(item["id"]) == service_id
                ]
                if len(matches) != 1:
                    await _answer_callback(callback, "⚠️ Откройте тексты заново.")
                    return
                service_id = matches[0]
            if registry is None or not is_service_admin(actor_id, service_id):
                await _answer_callback(callback, "❌ Недостаточно прав.")
                return
            service = registry.get_service(service_id)
            if service is None:
                await _answer_callback(callback, "⚠️ Служение не найдено.")
                return
            tz = context.timezone
            now = datetime.now(tz)
            origin = None
            if text_action and arg and "~" in arg:
                arg, origin = arg.split("~", 1)
                if (not re.fullmatch(r"[0-9]{6}\.[0-9]{1,6}", origin)
                        or graph_month(origin[:6], now.date()) is None):
                    await _answer_callback(callback, "⚠️ Откройте график заново.")
                    return
            if action in {"automonths", "autohelp"} or (
                action == "pfree" and graph_month(arg, now.date()) is None
            ):
                await _answer_callback(callback, "⚠️ Кнопка устарела. Выберите месяц в «Графике».")
                return
            if action == "pxfer":
                publication_owner.transfer_saved = False
                try:
                    await transfer_to_draft(callback, service, actor_id, arg, now, publication_owner)
                except Exception:
                    if not publication_owner.transfer_saved:
                        raise
                    debug.exception("Не удалось обновить экран после переноса замен")
                    # The transaction already authorized the actor. Avoid another
                    # database lookup when the refresh itself may have lost SQLite.
                    if publication_guard():
                        try:
                            await callback.message.answer(
                                "✅ Замены перенесены в черновик, но не удалось обновить экран. "
                                "Откройте «График → Изменить» заново.",
                                parse_mode=None,
                            )
                        except Exception:
                            debug.exception("Не удалось отправить подтверждение переноса замен")
                return
            year, month = readiness.target_month(now.date())
            key = f"{year:04d}-{month:02d}"
            settings = registry.get_readiness_settings(service_id)
            member_pending = pending_inputs.get(actor_id)
            month_navigation = action in {"pfree", "phelp", "pview"} or (
                action in {"open", "help"} and arg is not None
            )
            save_pending = member_pending if action == "pbulksave" else None
            save_snapshot = (
                copy_plan_slots(save_pending["working_slots"])
                if save_pending and save_pending.get("bulk_editor") else None
            )
            if action in {"addmt", "addms"} and not (
                member_pending
                and member_pending.get("operation") == "readiness_member"
                and member_pending.get("service_id") == service_id
                and (arg or "").split(".")[0] == member_pending.get("token")
            ):
                await answer_quietly(callback, "⚠️ Этот экран уже устарел.")
                return
            if action in {"ownp", "owns"} and not (
                member_pending
                and member_pending.get("operation") == "readiness_own"
                and member_pending.get("service_id") == service_id
                and (arg or "").split(".")[0] == member_pending.get("token")
            ):
                await answer_quietly(callback, "⚠️ Этот экран уже устарел.")
                return
            plan_pending = member_pending
            if action in {
                "padd", "prem", "pclear", "pnew", "pday", "pdset",
                "pslotother", "pslotmain", "pslothelp", "pslotreturn", "pslotpage",
            } and not (
                plan_pending
                and plan_pending.get("operation") == "readiness_plan"
                and plan_pending.get("service_id") == service_id
                and (arg or "").split(".")[0] == plan_pending.get("token")
            ):
                await answer_quietly(callback, "⚠️ Этот экран уже устарел.")
                return
            if action in {
                "pbulkdel", "pbulkkeep", "pbulktask", "pbulkback",
                "pbulkadd", "pbulksave",
            }:
                token_parts = (arg or "").split(".")
                if not (
                    plan_pending
                    and plan_pending.get("operation") == "readiness_plan"
                    and plan_pending.get("service_id") == service_id
                    and len(token_parts) >= 3
                    and token_parts[2] == plan_pending.get("token")
                ):
                    await answer_quietly(
                        callback, "⚠️ Экран устарел — повторите выбор."
                    )
                    return
            if publication_owner is not None:
                token_parts = (arg or "").split(".")
                source_id = getattr(callback.message, "message_id", None)
                if (
                    not member_pending or member_pending.get("operation") != "plan_warning"
                    or member_pending.get("service_id") != service_id
                    or (source_id is not None and source_id != publication_owner.screen)
                    or len(token_parts) != 3 or token_parts[-1] != member_pending.get("token")
                ):
                    await answer_quietly(callback, "⚠️ Экран устарел — откройте предпросмотр заново.")
                    return
                await clean_previous_menu(callback.message, debug)
                if not owns_plan_screen(actor_id, publication_owner):
                    raise PlanEditorStale()
                member_pending.pop("menu_message_id", None)
            elif action == "pformat":
                await answer_quietly(callback, "⚠️ Этот экран уже устарел. Откройте график заново.")
                return
            elif month_navigation or action in {"pok", "pedit", "pdate"}:
                publication_owner = SimpleNamespace(
                    pending=member_pending, screen=(nav_state.get(actor_id) or {}).get("screen"),
                    from_graph=bool(
                        member_pending and member_pending.get("operation") == "graph_view"
                        and member_pending.get("service_id") == service_id
                        and member_pending.get("month") == arg
                    ),
                )
                if (
                    action == "pfree" and member_pending
                    and member_pending.get("operation") == "graph_view"
                    and not publication_owner.from_graph
                ):
                    await answer_quietly(callback, "⚠️ Этот экран уже устарел.")
                    return
                publication_guard = lambda: (
                    owns_plan_screen(actor_id, publication_owner)
                    and (not month_navigation or is_service_admin(actor_id, service_id))
                )
                source_id = getattr(callback.message, "message_id", None)
                if source_id is not None and source_id != publication_owner.screen:
                    await answer_quietly(callback, "⚠️ Этот экран уже устарел.")
                    return
                if not await clean_and_clear_pending_actor(actor_id, owns_screen=publication_guard):
                    await answer_quietly(callback, "⚠️ Этот экран уже устарел.")
                    return
                publication_owner.pending = None
                await clean_previous_menu(callback.message, debug)
                if not publication_guard():
                    await answer_quietly(callback, "⚠️ Этот экран уже устарел.")
                    return
            elif action in {
                "addmt", "addms", "padd", "prem", "pclear", "pnew", "pday",
                "pdset", "pslotother", "pslotmain", "pslothelp", "pslotreturn",
                "pslotpage", "ownp", "owns", "pbulkdel", "pbulkkeep",
                "pbulktask", "pbulkback", "pbulkadd", "pbulksave",
            }:
                # Выбор задач идёт в одной сессии — pending не сбрасывается.
                await clean_previous_menu(callback.message, debug)
                if pending_inputs.get(actor_id) is not member_pending or not member_pending:
                    await answer_quietly(callback, "⚠️ Этот экран уже устарел.")
                    return
                member_pending.pop("menu_message_id", None)
            else:
                await clean_and_clear_pending_actor(actor_id)
                await clean_previous_menu(callback.message, debug)
            if text_action and not is_service_admin(actor_id, service_id):
                await _answer_callback(callback, "❌ Недостаточно прав.")
                return
            notice = None
            if action == "summary":
                current = now.date().replace(day=1)
                raw_month, separator, raw_page = (arg or current.strftime("%Y%m")).partition(".")
                if raw_month not in {f"{y:04d}{m:02d}" for y, m in graph_months(current)}:
                    raise ValueError("Сводка доступна только за текущий и два следующих месяца.")
                if separator and not raw_page.isdecimal():
                    raise ValueError("Некорректная страница сводки.")
                await show_month_graph(
                    callback.message, actor_id, service_id, int(raw_page or 0),
                    summary=True, month=date(int(raw_month[:4]), int(raw_month[4:]), 1),
                )
                await _answer_callback(callback)
                return
            if action in {"month", "graphhelp"}:
                raw_month, separator, raw_page = (arg or "0").partition(".")
                month = None
                if separator:
                    month = graph_month(raw_month, now.date())
                    if month is None:
                        raise ValueError("График доступен только за текущий и два следующих месяца.")
                else:
                    raw_page = raw_month
                if not raw_page.isdecimal():
                    raise ValueError("Некорректная страница графика.")
                if action == "month":
                    await show_month_graph(
                        callback.message, actor_id, service_id, int(raw_page), month=month,
                    )
                    await _answer_callback(callback)
                    return
            if action == "graphhelp":
                displayed_month = month or now.date()
                web = editor_rows(callback.message, service_id, displayed_month.strftime("%Y-%m"))
                if web:
                    help_text = (
                        "🌐 Редактирование графика — правки черновика и утверждение.\n\n"
                        "⚙️ Параметры графика — история, сводка, замены, картинка, тексты, "
                        "вид отправки и публикация. Эти же действия доступны по шестерёнке в редакторе.\n\n"
                        "🗳 Опрос, 🧮 Авто и 📥 Yandex — способы подготовки графика.\n\n"
                        "📤 Отправить — проверить и отправить утверждённый график в чат."
                    )
                else:
                    help_text = (
                        "✏️ Изменить — исправить рабочую копию графика; "
                        "она станет действующей после утверждения.\n\n"
                        "🔁 Замены — заменить участника в утверждённом графике.\n\n"
                        "📥 Yandex — загрузить график из Excel на Яндекс Диске.\n\n"
                        "📝 Тексты — шаблоны опроса и публикации графика.\n\n"
                        "🗳 Опрос — настроить опрос и составить график по ответам.\n\n"
                        "🧮 Авто — открыть график выбранного месяца без пересчёта. "
                        "Если графика нет, бот покажет опрос этого месяца или составит "
                        "черновик без опроса.\n\n"
                        "📊 Сводка — посмотреть график и нагрузку участников "
                        "за выбранный месяц.\n\n"
                        "🖼 картинка — открыть PNG этого месяца в личном чате с ботом.\n\n"
                        "📤 Отправить — проверить и отправить утверждённый график в чат."
                    )
                await _send_dialog(
                    callback.message, f"❓ {service_label(service)} › График › Справка\n\n{help_text}",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        readiness_button(
                            "⬅️ К графику", "month", service_id,
                            f"{displayed_month:%Y%m}.{raw_page}",
                        ),
                    ]]),
                    _dialog_keep_rows=True, _dialog_text_limit=TELEGRAM_TEXT_LIMIT, parse_mode=None,
                )
                await _answer_callback(callback)
                return
            if action == "cgraph":
                current = now.date().replace(day=1)
                if arg != current.strftime("%Y%m"):
                    raise ValueError("Этот график больше не относится к текущему месяцу.")
                await show_month_graph(
                    callback.message, actor_id, service_id,
                    month=current,
                )
                await _answer_callback(callback)
                return
            if action in PLAN_ACTIONS:
                await on_plan_action(
                    callback, action, service, arg, actor_id, now,
                    save_snapshot=save_snapshot, save_pending=save_pending,
                    publication_owner=publication_owner, initial_guard=publication_guard,
                    editor_pending=member_pending if action in {
                        "padd", "prem", "pclear", "pnew", "pday", "pdset",
                        "pslotother", "pslotmain", "pslothelp", "pslotreturn",
                        "pslotpage", "pbulkdel", "pbulkkeep", "pbulktask",
                        "pbulkback", "pbulkadd", "pbulksave",
                    } else None,
                )
                return
            if action in {
                "start", "skip", "unskip", "progress", "extend", "finish",
                "restart", "restartok",
            } and arg != f"{year:04d}{month:02d}":
                # Экран показан до смены месяца — действие относилось бы
                # к другому месяцу.
                await show_readiness(
                    callback.message, service_id,
                    "⚠️ Экран устарел — месяц опроса сменился",
                )
                await _answer_callback(callback)
                return
            if action == "open":
                if arg is not None:
                    selected_month = graph_month(arg, now.date())
                    if selected_month is None:
                        raise ValueError("Экран устарел. Откройте график заново.")
                    run = registry.get_readiness_run(service_id, selected_month.strftime("%Y-%m"))
                    if run is None or run["status"] == "skipped":
                        await show_month_graph(
                            callback.message, actor_id, service_id, month=selected_month,
                            notice="⚠️ Опрос этого месяца больше недоступен.",
                        )
                    elif arg == f"{year:04d}{month:02d}":
                        await show_readiness(
                            callback.message, service_id, back_month=arg, owns_screen=publication_guard,
                        )
                    else:
                        await show_readiness_progress(
                            callback.message, service, run, from_auto=True, owns_screen=publication_guard,
                        )
                    await _answer_callback(callback)
                    return
            elif action == "overview":
                await show_readiness_overview(callback.message, service_id)
                await _answer_callback(callback)
                return
            elif action == "format":
                if readiness.uses_window_options(
                    registry.plan_tasks(service_id), settings
                ):
                    await _send_dialog(
                        callback.message,
                        f"📋 {service_label(service)} › График › Опрос › Варианты\n\n"
                        "Для служения с одной задачей и диапазоном дней опрос "
                        "показывает периоды автоматически.\n\n"
                        "Чтобы вернуться к вариантам по датам, измените дни служения.",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                            [readiness_button("📆 Дни служения", "days", service_id)],
                            [readiness_button("⬅️ К опросу", "open", service_id)],
                        ]),
                        _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
                    )
                    await _answer_callback(callback)
                    return
                await _send_dialog(
                    callback.message,
                    f"📋 {service_label(service)} › График › Опрос › Варианты\n\n"
                    "«Только даты» — один ответ на дату, без названий задач.\n"
                    "«Даты + задачи» — один ответ на дату с перечнем задач.\n"
                    "«Даты и задачи отдельно» — отдельный ответ на каждую пару "
                    "даты и задачи.\n\n"
                    "В первых двух вариантах выбор даты означает готовность "
                    "ко всем доступным вам задачам в этот день.\n\n"
                    "Настройка действует на следующий запуск. Уже отправленный "
                    "опрос и его ответы не меняются.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [readiness_button(
                            ("✅ " if mode == readiness.poll_format(settings) else "")
                            + label, "fmt", service_id, mode,
                        )] for mode, label in readiness.POLL_FORMAT_LABELS.items()
                    ] + [[readiness_button("⬅️ К опросу", "open", service_id)]]),
                    _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
                )
                await _answer_callback(callback)
                return
            elif action == "fmt":
                if readiness.uses_window_options(
                    registry.plan_tasks(service_id), settings
                ):
                    await _answer_callback(callback, "⚠️ Формат изменился — откройте варианты заново")
                    return
                if arg not in readiness.POLL_FORMAT_LABELS:
                    await _answer_callback(callback, "⚠️ Неизвестный формат")
                    return
                registry.set_readiness_settings(
                    actor_id, service_id, dates_only=arg != "tasks",
                    hide_poll_task_names=arg == "plain",
                )
                notice = "✅ Варианты: " + readiness.POLL_FORMAT_LABELS[arg].lower()
            elif action == "help":
                await _send_dialog(
                    callback.message,
                    f"❓ {service_label(service)} › График › Опрос › Справка\n\n"
                    "👁 Обзор показывает вступительное сообщение, вопрос и "
                    "варианты опроса — без отправки в чат.\n\n"
                    "📋 Варианты — даты с задачами или только фактические "
                    "даты, общие для всех доступных человеку задач.\n\n"
                    "🟢 Включить — разрешить автоматический запуск. Запуск "
                    "вручную доступен отдельно.\n\n"
                    "🗳 Запуск / ⏭ Пропуск — запустить опрос на месяц или "
                    "не запускать его автоматически.\n\n"
                    "↔️ «Наоборот» меняет смысл выбора: отмечайте даты, когда "
                    "не сможете служить.\n\n"
                    "«Команда», сроки и дни задают состав и параметры "
                    "распределения. График становится действующим только "
                    "после проверки и утверждения.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        readiness_button("⬅️ К опросу", "open", service_id, arg),
                    ]]),
                    _dialog_guard=publication_guard,
                    parse_mode=None,
                )
                await _answer_callback(callback)
                return
            elif action == "toggle":
                registry.set_readiness_settings(
                    actor_id, service_id, enabled=not settings["enabled"]
                )
                notice = (
                    "🔕 Автозапуск выключен" if settings["enabled"]
                    else "🟢 Автозапуск включён"
                )
            elif action == "rev":
                enabled = not settings["reverse_poll"]
                registry.set_readiness_settings(
                    actor_id, service_id, reverse_poll=enabled
                )
                notice = (
                    "↔️ Режим «Наоборот» включён — отмеченные даты "
                    "недоступны"
                    if enabled else
                    "↔️ Режим «Наоборот» выключен — отмеченные даты доступны"
                )
            elif action == "start":
                await _answer_callback(callback, "⏳ Запускаю опрос…")
                async with readiness.service_lock(service_id):
                    try:
                        await readiness.launch_run(
                            context.bot, registry, service, year, month,
                            readiness.manual_deadline(now, settings), tz,
                            debug, TELEGRAM_TEXT_LIMIT, actor_id=actor_id,
                        )
                        notice = "✅ Опрос отправлен в чат служения"
                    except ValueError as exc:
                        notice = f"⚠️ {exc}"
                    except Exception:  # noqa: BLE001
                        debug.exception("Не удалось запустить опрос готовности")
                        notice = "❌ Опрос отправить не удалось"
                await show_readiness(callback.message, service_id, notice)
                return
            elif action == "restart":
                run = registry.get_readiness_run(service_id, key)
                running = run is not None and run["status"] == "open"
                question = (
                    f"🔄 Перезапустить опрос на {month_title(year, month)}?\n\n"
                    "Опрос в чате будет остановлен, все ответы удалены, и "
                    "в чат уйдёт новый опрос."
                    if running else
                    f"▶️ Запустить опрос на {month_title(year, month)} "
                    "заново?\n\nОтветы завершённого опроса будут удалены, "
                    "в чат уйдёт новый опрос."
                )
                approved = registry.get_schedule_plan(service_id, key)
                if approved is not None and approved["approved"] is not None:
                    question += " Утверждённый график останется действующим."
                if approved and approved["draft_changed"]:
                    question += " Текущий черновик перейдёт в архив после запуска опроса."
                await _send_dialog(
                    callback.message,
                    question + " Отвечать придётся заново.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [readiness_button(
                            "✅ Да, перезапустить" if running
                            else "✅ Да, запустить заново",
                            "restartok", service_id, arg,
                        )],
                        [readiness_button("⬅️ К опросу", "open", service_id)],
                    ]),
                    _dialog_keep_rows=True,
                    parse_mode=None,
                )
                await _answer_callback(callback)
                return
            elif action == "restartok":
                await _answer_callback(callback, "⏳ Перезапускаю опрос…")
                async with readiness.service_lock(service_id):
                    run = registry.get_readiness_run(service_id, key)
                    if run is not None and run["status"] == "skipped":
                        notice = "⚠️ Месяц пропущен — сначала «↩️ Не пропускать»"
                    elif run is not None and not run["poll_stopped"] and not (
                        await readiness.stop_run_poll(context.bot, run, debug)
                    ):
                        # Опрос в чате не подтверждён остановленным — иначе
                        # в чате остались бы два открытых опроса.
                        notice = (
                            "⚠️ Не удалось остановить опрос в чате — "
                            "перезапуск отменён, попробуйте позже"
                        )
                    else:
                        if run is not None:
                            registry.mark_readiness_run(
                                run["id"], poll_stopped=True
                            )
                            # Старый опрос откладывается: при сбое отправки
                            # нового он вернётся вместе с ответами; если бот
                            # прервётся — его разберёт ежеминутная проверка.
                            registry.move_readiness_run(
                                run["id"], f"{key}#{run['id']}"
                            )
                        try:
                            await readiness.launch_run(
                                context.bot, registry, service, year, month,
                                readiness.manual_deadline(now, settings), tz,
                                debug, TELEGRAM_TEXT_LIMIT, actor_id=actor_id,
                            )
                        except Exception as exc:  # noqa: BLE001
                            if run is not None and registry.get_readiness_run(
                                service_id, key
                            ) is not None:
                                # Новый опрос мог появиться в чате (ответ
                                # Telegram потерян) — месяц за ним; прежние
                                # ответы, как и обещал перезапуск, удаляются.
                                registry.delete_readiness_run(run["id"])
                            elif run is not None:
                                # Опрос в чате остановлен — вернуть закрытым;
                                # итог шлётся, только если ещё не был.
                                registry.move_readiness_run(run["id"], key)
                                registry.close_readiness_run(run["id"])
                            if isinstance(exc, ValueError):
                                notice = f"⚠️ {exc}"
                            else:
                                debug.exception(
                                    "Не удалось перезапустить опрос готовности"
                                )
                                notice = (
                                    "❌ Новый опрос отправить не удалось — "
                                    "прежние ответы сохранены"
                                )
                        else:
                            notice = "✅ Новый опрос отправлен в чат служения"
                            if run is not None:
                                try:
                                    registry.delete_readiness_run(run["id"])
                                except sqlite3.Error:
                                    # Разберёт ежеминутная проверка.
                                    debug.exception(
                                        "Не удалось удалить прежний опрос %s",
                                        run["id"],
                                    )
                await show_readiness(callback.message, service_id, notice)
                return
            elif action == "skip":
                # Под той же блокировкой, что и автозапуск: пропуск либо
                # успевает раньше запуска, либо видит идущий опрос.
                async with readiness.service_lock(service_id):
                    parked = any(
                        item["service_id"] == service_id
                        and item["month"].split("#")[0] == key
                        for item in registry.list_parked_readiness_runs()
                    )
                    if parked:
                        # Прерванный перезапуск ещё не разобран — пропуск
                        # стёр бы ответы прежнего опроса.
                        notice = (
                            "⚠️ Опрос этого месяца восстанавливается после "
                            "перезапуска — попробуйте через минуту"
                        )
                    else:
                        try:
                            registry.create_readiness_run(
                                service_id, key, status="skipped"
                            )
                            notice = (
                                f"⏭ {month_title(year, month)}: опрос не "
                                "запустится автоматически. График можно "
                                "составить без опроса — «🧮 Составить без "
                                "опроса»"
                            )
                        except ValueError as exc:
                            notice = f"⚠️ {exc}"
            elif action == "unskip":
                async with readiness.service_lock(service_id):
                    run = registry.get_readiness_run(service_id, key)
                    if run is not None and run["status"] == "skipped":
                        registry.delete_readiness_run(run["id"])
                notice = "↩️ Пропуск отменён"
            elif action in {"progress", "extend", "finish"}:
                run = registry.get_readiness_run(service_id, key)
                if run is None or run["status"] == "skipped":
                    notice = "⚠️ Опрос на этот месяц не идёт"
                elif action == "extend":
                    async with readiness.service_lock(service_id):
                        run = registry.get_readiness_run(service_id, key)
                        expired = readiness.deadline_of(run) <= now
                        # +1 день по местному времени (переход на зимнее
                        # время не сдвигает час окончания).
                        local = readiness.deadline_of(run).astimezone(tz)
                        new_deadline = datetime.combine(
                            local.date() + timedelta(days=1),
                            local.time(), tzinfo=tz,
                        )
                        if expired:
                            # Срок прошёл, итог подведёт ближайшая проверка.
                            notice = "⚠️ Срок опроса уже прошёл"
                        elif (
                            new_deadline.astimezone(tz).date()
                            > readiness.latest_deadline_day(run)
                        ):
                            notice = (
                                "⚠️ Срок не может выйти за начало месяца "
                                "опроса"
                            )
                        elif registry.set_readiness_deadline(
                            run["id"], new_deadline.isoformat()
                        ):
                            notice = (
                                "⏳ Срок продлён до "
                                + readiness.local_text(new_deadline, tz)
                            )
                        else:
                            notice = "⚠️ Опрос уже завершён"
                elif action == "finish":
                    await _answer_callback(callback, "⏳ Завершаю опрос…")
                    async with readiness.service_lock(service_id):
                        closed = await readiness.close_run(
                            context.bot, registry, run, service, tz,
                            context.admin_id, debug, TELEGRAM_TEXT_LIMIT,
                            getattr(
                                context, "load_upcoming_service_events", None
                            ),
                        )
                    notice = (
                        "⏹ Опрос завершён, итог отправлен админам"
                        if closed else "⚠️ Опрос уже завершён"
                    )
                    await show_readiness(callback.message, service_id, notice)
                    return
                else:
                    await _answer_callback(callback, "⏳ Считаю…")
                    await show_readiness_progress(
                        callback.message, service, run
                    )
                    return
            elif action == "dur" and arg is None:
                await show_readiness_choice(
                    callback.message, service_id,
                    "⏳ Сколько дней идёт опрос?",
                    [(f"{days} дн.", str(days)) for days in range(1, 7)],
                    "dur", str(settings["duration_days"]),
                )
                await _answer_callback(callback)
                return
            elif action == "time" and arg is None:
                await show_readiness_choice(
                    callback.message, service_id,
                    "🕒 Во сколько запускать опрос?",
                    [(value, value.replace(":", "")) for value in READINESS_TIMES],
                    "time", settings["start_time"].replace(":", ""),
                )
                await _answer_callback(callback)
                return
            elif action == "dlt" and arg is None:
                await show_readiness_choice(
                    callback.message, service_id,
                    "⏳ Во сколько заканчивается опрос?",
                    [
                        (value, value.replace(":", ""))
                        for value in READINESS_DEADLINES
                    ],
                    "dlt", settings["deadline_time"].replace(":", ""),
                )
                await _answer_callback(callback)
                return
            elif action == "texts":
                await show_readiness_texts(callback.message, service_id, origin=origin)
                await _answer_callback(callback)
                return
            elif action == "phr":
                await show_readiness_phrases(callback.message, service_id, origin=origin)
                await _answer_callback(callback)
                return
            elif action == "own":
                await show_own_days(callback.message, actor_id, service_id)
                await _answer_callback(callback)
                return
            elif action == "repl":
                # Замены (решение 17, 5в) — в разделе «📅 График».
                await open_replace_dates(callback.message, actor_id, service_id)
                await _answer_callback(callback)
                return
            elif action in {"ownp", "owns"}:
                own = pending_inputs[actor_id]
                parts_arg = (arg or "").split(".")
                index = int(parts_arg[1]) if len(parts_arg) > 1 and (
                    parts_arg[1].isdigit()
                ) else -1
                if not 0 <= index < len(own["names"]):
                    raise ValueError("Экран устарел — откройте список заново.")
                name = own["names"][index]
                if action == "ownp":
                    buttons = [
                        readiness_button(
                            f"📅 {member_day_label(offset)}", "owns",
                            service_id, f"{own['token']}.{index}.{offset}",
                        )
                        for offset in MEMBER_DAYS
                    ]
                    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
                    rows.append([readiness_button(
                        "↩️ Как у всех", "owns", service_id,
                        f"{own['token']}.{index}.n",
                    )])
                    rows.append([readiness_button(
                        "⬅️ К списку", "own", service_id
                    )])
                    await _send_dialog(
                        callback.message,
                        f"📅 Свой день · {name}\n\nВ какой день человек служит "
                        "каждую неделю относительно воскресенья графика? "
                        "Например, чт — «вс −3». «Как у всех» — дни служения "
                        "раздела. Для одной недели — в правке графика.",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                        _dialog_keep_rows=True,
                        _dialog_keyboard_limit=sum(len(row) for row in rows),
                        parse_mode=None,
                    )
                    await _answer_callback(callback)
                    return
                value = parts_arg[2] if len(parts_arg) > 2 else ""
                offset = None if value == "n" else int(value)
                registry.set_service_member_day(
                    actor_id, service_id, name, offset
                )
                await show_own_days(
                    callback.message, actor_id, service_id,
                    f"✅ {name}: " + (
                        member_day_label(offset) if offset is not None
                        else "как у всех"
                    ),
                )
                await _answer_callback(callback)
                return
            elif action == "lim" and (arg is None or arg.startswith("m")):
                title, options = month_limit_choices(arg or "")
                current = service_month_limit(registry, service_id)
                await show_readiness_choice(
                    callback.message, service_id,
                    "🔢 Служений в месяц для всех в служении\n\n" + (
                        title or
                        "Максимум — желательный, при необходимости может "
                        "быть превышен; минимум — бот старается дать не "
                        "меньше. Личный "
                        "лимит — в карточке человека, он главнее."
                    ),
                    options, "lim",
                    "n" if current is None else
                    f"{current[0]}_{'x' if current[1] is None else current[1]}",
                )
                await _answer_callback(callback)
                return
            elif action == "lim":
                low, high = month_limit_value(arg)
                registry.set_readiness_settings(
                    actor_id, service_id, month_min=low, month_max=high,
                )
                notice = "✅ Служений в месяц: " + month_limit_label((low, high))
            elif action == "days" and arg is None:
                await show_readiness_choice(
                    callback.message, service_id,
                    "📆 В какие дни выполняется служение? Окно вокруг "
                    "воскресенья — в графике и публикации (Уборка: сб–пн).",
                    [(label, f"{low}_{high}") for (low, high), label
                     in DAY_WINDOWS.items()],
                    "days",
                    f"{settings['day_from']}_{settings['day_to']}",
                )
                await _answer_callback(callback)
                return
            elif action == "days" and arg is not None:
                low, _, high = arg.partition("_")
                window = (int(low), int(high))
                if window not in DAY_WINDOWS:
                    raise ValueError("Неизвестное окно дней.")
                registry.set_readiness_settings(
                    actor_id, service_id, day_from=window[0], day_to=window[1],
                )
                notice = f"✅ Дни служения: {DAY_WINDOWS[window]}"
            elif action == "rem" and arg is None:
                await show_readiness_choice(
                    callback.message, service_id,
                    "🔔 Когда напомнить не ответившим?",
                    [("выключено", "0")] + [
                        (f"за {days} дн.", str(days))
                        for days in range(1, settings["duration_days"])
                    ],
                    "rem", str(settings["remind_days"]),
                )
                await _answer_callback(callback)
                return
            elif action == "tpl" and arg in READINESS_TEXTS:
                await show_readiness_text(callback.message, service_id, arg, origin=origin)
                await _answer_callback(callback)
                return
            elif action == "addm" and arg and arg.count(".") == 1 and (
                arg.split(".")[0] != f"{year:04d}{month:02d}"
            ):
                notice = "⚠️ Экран устарел — месяц опроса сменился"
            elif action == "addm" and arg and arg.split(".")[-1].isdigit():
                arg = arg.split(".")[-1]
                run = registry.get_readiness_run(service_id, key)
                answer = next(
                    (
                        item for item in (
                            registry.list_readiness_answers(run["id"])
                            if run is not None else []
                        )
                        if item["telegram_id"] == int(arg)
                    ),
                    None,
                )
                # Человек уже в составе (без задач) — привязать задачи к нему,
                # а не заводить второго по имени из Telegram.
                known = next(
                    (
                        person for person in registry.readiness_people(service_id)
                        if answer is not None
                        and person["telegram_id"] == answer["telegram_id"]
                    ),
                    None,
                )
                name = (
                    known["name"] if known is not None
                    else (answer or {}).get("full_name", "").strip()
                    or (
                        f"@{answer['username']}"
                        if answer and answer["username"] else ""
                    )
                )
                if answer is None:
                    notice = "⚠️ Ответ не найден — откройте ход опроса заново"
                elif not name:
                    notice = (
                        "⚠️ У человека нет имени в Telegram — добавьте его "
                        "через «👥 Команда»"
                    )
                else:
                    pending_inputs[actor_id] = {
                        "operation": "readiness_member",
                        "service_id": service_id,
                        "telegram_id": answer["telegram_id"],
                        "username": answer["username"],
                        "name": name,
                        "dates": answer["dates"],
                        # Список задач экрана: отметка — по индексу в нём.
                        # Служение без задач — одна «задача» с его названием
                        # (как в графике Excel), сразу отмечена.
                        "tasks": [
                            task["name"]
                            for task in registry.plan_tasks(service_id)
                        ],
                        "selected": [
                            task["name"]
                            for task in registry.plan_tasks(service_id)
                            if task["implicit"]
                        ],
                        "step": "readiness_member",
                        # Кнопки экрана — только для этого человека.
                        "token": secrets.token_urlsafe(6),
                    }
                    await show_readiness_member(
                        callback.message, actor_id, service_id
                    )
                    await _answer_callback(callback)
                    return
            elif action == "addmt" and arg and arg.split(".")[-1].isdigit():
                tasks = pending_inputs[actor_id]["tasks"]
                selected = pending_inputs[actor_id]["selected"]
                index = int(arg.split(".")[-1])
                if index < len(tasks):
                    task = tasks[index]
                    if task in selected:
                        selected.remove(task)
                    else:
                        selected.append(task)
                await show_readiness_member(callback.message, actor_id, service_id)
                await _answer_callback(callback)
                return
            elif action == "addms":
                member = pending_inputs[actor_id]
                if not member["selected"]:
                    await show_readiness_member(
                        callback.message, actor_id, service_id,
                        "⚠️ Выберите хотя бы одну задачу",
                    )
                    await _answer_callback(callback)
                    return
                try:
                    registry.bind_service_member(
                        actor_id, service_id, member["name"],
                        member["telegram_id"], member["username"],
                        tasks=member["selected"], from_readiness=True,
                    )
                except ValueError as exc:
                    # Выбор задач сохраняется — можно вернуться к опросу.
                    await show_readiness_member(
                        callback.message, actor_id, service_id,
                        _status_text(str(exc), "⚠️"),
                    )
                    await _answer_callback(callback)
                    return
                pending_inputs.pop(actor_id, None)
                notice = (
                    f"✅ {member['name']} в составе: "
                    + ", ".join(member["selected"])
                )
                async with readiness.service_lock(service_id):
                    run = registry.get_readiness_run(service_id, key)
                    plan = registry.get_schedule_plan(service_id, key)
                    if run is not None and run["status"] == "closed" and (
                        plan is not None
                    ):
                        if (plan["edited"] or plan["approved"] is not None) and (
                            plan["run_id"] == run["id"]
                        ):
                            # Правки или утверждённый график не пересчитываются
                            # без спроса.
                            notice += (
                                "\nℹ️ График не пересчитан (есть правки или он "
                                "утверждён) — «🔄 Пересчитать», чтобы учесть "
                                "нового участника"
                            )
                        else:
                            try:
                                plan = await schedule_plan.build_draft(
                                    registry, run,
                                    getattr(context, "load_upcoming_service_events", None),
                                    debug, actor_id=actor_id,
                                )
                            except StaleDraftRefresh:
                                notice += (
                                    "\n⚠️ Участник добавлен, но ответы или настройки изменились "
                                    "во время расчёта. Прежний график сохранён. "
                                    "Нажмите «🔄 Пересчитать», чтобы учесть нового участника."
                                )
                            else:
                                notice += "\n🔄 График пересчитан"
                if run is not None and run["status"] == "closed" and (
                    plan is not None
                ):
                    await show_plan(callback.message, service, run, plan, notice)
                    await _answer_callback(callback)
                    return
                if run is not None and run["status"] != "skipped":
                    await show_readiness_progress(
                        callback.message, service, run, notice
                    )
                    await _answer_callback(callback)
                    return
            elif action == "people" and arg in {"o", "t"}:
                await show_task_people(callback.message, service_id, arg)
                await _answer_callback(callback)
                return
            elif action == "alloc" and arg in {"o", "t"}:
                await show_allocation_priority(callback.message, service_id, arg)
                await _answer_callback(callback)
                return
            elif action == "allocset" and arg:
                value, separator, back = arg.partition(".")
                if (
                    not separator or value not in {"1", "2"}
                    or back not in {"o", "t"}
                ):
                    raise ValueError("Неизвестный приоритет распределения.")
                allocation_priority = int(value)
                registry.set_readiness_settings(
                    actor_id, service_id,
                    allocation_priority=allocation_priority,
                )
                await show_task_people(
                    callback.message, service_id, back,
                    "✅ Приоритет распределения: "
                    + readiness.ALLOCATION_PRIORITY_LABELS[
                        allocation_priority
                    ],
                )
                await _answer_callback(callback)
                return
            elif action in {"ppick", "pset"} and arg:
                parts_arg = arg.split(".")
                back = parts_arg[-1] if parts_arg[-1] in {"o", "t"} else "o"
                # Позиция задачи; «s» — служение без задач.
                task = next(
                    (
                        item for item in registry.plan_tasks(service_id)
                        if item["position"] == parts_arg[0]
                    ),
                    None,
                )
                if task is None:
                    raise ValueError("Задача больше не существует.")
                if action == "ppick":
                    await show_task_people_choice(
                        callback.message, service_id, task, back
                    )
                else:
                    low, high = int(parts_arg[1]), int(parts_arg[2])
                    if task["implicit"]:
                        registry.set_readiness_settings(
                            actor_id, service_id,
                            people_needed=low, people_max=high,
                        )
                    else:
                        registry.set_service_task_people_needed(
                            actor_id, service_id, task["name"], low, high
                        )
                    await show_task_people(
                        callback.message, service_id, back,
                        f"✅ «{task['name']}»: нужно людей — "
                        + (str(low) if low == high else f"{low}–{high}"),
                    )
                await _answer_callback(callback)
                return
            elif action == "tplprev" and arg in READINESS_TEXTS and not (
                arg.startswith("ph.")
            ):
                if arg in {"pub", "pubupd"}:
                    if origin:
                        year, month = int(origin[:4]), int(origin[4:6])
                        key = f"{year:04d}-{month:02d}"
                    note = f"График на {month_title(year, month)}."
                else:
                    # Шаблоны опроса относятся к месяцу самого опроса.
                    run = registry.get_readiness_run(service_id, key)
                    deadline = readiness.preview_deadline(run, settings, year, month, now)
                    note = readiness.preview_note(run, settings, year, month, now)
                if arg == "intro":
                    range_poll = readiness.uses_window_options(
                        registry.plan_tasks(service_id), settings,
                    )
                    body = readiness.intro_text(
                        service, registry.readiness_people(service_id),
                        year, month, deadline, tz, settings["intro_template"],
                        readiness.phrase(settings, "own_days"),
                        settings["reverse_poll"],
                        range_poll=range_poll,
                    )
                    where = "в чате служения перед опросом"
                elif arg == "q":
                    range_poll = readiness.uses_window_options(
                        registry.plan_tasks(service_id), settings,
                    )
                    body = readiness.question_text(
                        service, year, month, settings["question_template"],
                        settings["reverse_poll"],
                        range_poll=range_poll,
                    )
                    where = "вопрос над вариантами опроса"
                elif arg in {"rem", "chat"}:
                    body = readiness.reminder_text(
                        service,
                        {"month": key, "deadline": deadline.isoformat()},
                        tz, settings[READINESS_TEXTS[arg][0]],
                        chat=arg == "chat",
                    )
                    where = (
                        "в чате служения, ответом на опрос" if arg == "chat"
                        else "лично тем, кто не ответил"
                    )
                elif arg in {"pub", "pubupd"}:
                    body = schedule_plan.publication_title(
                        service, key, arg == "pubupd", settings,
                    )
                    where = (
                        "заголовок обновлённого графика в чате служения"
                        if arg == "pubupd"
                        else "заголовок графика в чате служения"
                    )
                else:
                    body = readiness.closed_text(
                        service, {"month": key}, settings["closed_template"],
                    )
                    where = "в чате служения, когда опрос завершён"
                await _send_dialog(
                    callback.message,
                    f"👁 Предпросмотр · {where}\n"
                    f"ℹ️ {note}"
                    + (
                        " Упоминания — текущий состав."
                        if arg == "intro" else ""
                    )
                    + "\n\n──────────────────\n\n" + body,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        text_button("⬅️ К тексту", "tpl", service_id, arg, origin=origin)
                    ]]),
                    _dialog_guard=lambda: is_service_admin(actor_id, service_id),
                    _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
                    parse_mode=None,
                )
                await _answer_callback(callback)
                return
            elif action == "tpledit" and arg in READINESS_TEXTS:
                await ask_readiness_text(
                    callback.message, actor_id, service_id, arg, origin=origin
                )
                await _answer_callback(callback)
                return
            elif action == "tplreset" and arg in READINESS_TEXTS:
                save_readiness_text(registry, actor_id, service_id, arg, None)
                await show_readiness_text(
                    callback.message, service_id, arg,
                    "🔄 Возвращён встроенный текст", origin=origin,
                )
                await _answer_callback(callback)
                return
            elif action in {"dur", "rem"} and arg is not None:
                field = "duration_days" if action == "dur" else "remind_days"
                registry.set_readiness_settings(
                    actor_id, service_id, **{field: int(arg)}
                )
                notice = "✅ Сохранено"
            elif action in {"time", "dlt"} and arg is not None:
                if len(arg) != 4 or not arg.isdigit():
                    raise ValueError("Некорректное время.")
                field = "start_time" if action == "time" else "deadline_time"
                registry.set_readiness_settings(
                    actor_id, service_id, **{field: f"{arg[:2]}:{arg[2:]}"}
                )
                notice = "✅ Сохранено"
            else:
                notice = "⚠️ Неизвестное действие"
            await show_readiness(callback.message, service_id, notice)
            await _answer_callback(callback)
        except PlanEditorStale:
            await answer_quietly(callback, "⚠️ Этот экран уже устарел.")
        except PermissionError as exc:
            await answer_quietly(callback, _status_text(str(exc), "⚠️"))
        except ValueError as exc:
            if publication_guard is not None and not publication_guard():
                await answer_quietly(callback, _status_text(str(exc), "⚠️"))
                return
            await show_readiness_safely(
                callback.message, service_id, _status_text(str(exc), "⚠️"),
                owns_screen=publication_guard,
            )
            await answer_quietly(callback, _status_text(str(exc), "⚠️"))
        except Exception:  # noqa: BLE001
            # Меню уже удалено — показать экран заново, а не пустоту.
            debug.exception("Ошибка опроса готовности")
            if publication_guard is not None and not publication_guard():
                await answer_quietly(callback, "❌ Не удалось выполнить действие.")
                return
            await show_readiness_safely(
                callback.message, service_id, "❌ Не удалось выполнить действие",
                owns_screen=publication_guard,
            )
            await answer_quietly(callback, "❌ Не удалось выполнить действие.")

    async def answer_quietly(callback: CallbackQuery, text: str) -> None:
        """Ответ на нажатие мог уже уйти (или устареть) — не мешает экрану."""
        try:
            await _answer_callback(callback, text)
        except TelegramAPIError:
            debug.debug("Ответ на нажатие не отправлен", exc_info=True)

    async def show_readiness_safely(
        message: Message, service_id: str, notice: str, *, owns_screen=None
    ) -> None:
        try:
            await show_readiness(message, service_id, notice, owns_screen=owns_screen)
        except Exception:  # noqa: BLE001
            debug.exception("Не удалось показать экран опроса готовности")

    def excel_roster_lines(changes: list[dict], *, applied: bool = False) -> list[str]:
        if not changes:
            return []
        new_tasks = {change["task"] for change in changes if change["kind"] == "task"}
        lines = ["", "Справочник обновлён" if applied else "При подтверждении обновится справочник"]
        for change in changes:
            task = change["task"]
            if change["kind"] == "task":
                names = [
                    item["name"] for item in changes
                    if item["kind"] == "assignment" and item["task"] == task
                ]
                label = "Добавлена задача" if applied else "Новая задача"
                lines.append(f"• {label} «{task}»" + (" — " + ", ".join(names) if names else ""))
            elif task not in new_tasks:
                label = "Восстановлено назначение" if applied else "Восстановится назначение"
                lines.append(f"• {label} «{task}» — {change['name']}")
        return lines

    @admin_router.callback_query(F.data.startswith("xls:"))
    async def on_excel_schedule(callback: CallbackQuery) -> None:
        """«📊 График Excel»: «📥 Yandex» для выбранного месяца → предпросмотр →
        «✅ Подтвердить» (график из Excel — итоговый в боте) / «❌ Отмена»."""
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback)
            return
        parts = callback.data.split(":")
        if len(parts) != 4:
            await _answer_callback(callback, "⚠️ Меню устарело.")
            return
        _, action, service_id, arg = parts
        actor_id = callback.from_user.id
        registry = service_registry()
        service = service_by_id(registry, service_id) if registry else None
        if service is None or not is_service_admin(actor_id, service_id):
            await _answer_callback(callback, "❌ Недостаточно прав.")
            return
        message = callback.message
        dialog_owner = SimpleNamespace(
            pending=pending_inputs.get(actor_id),
            screen=(nav_state.get(actor_id) or {}).get("screen"),
        )
        source_id = getattr(message, "message_id", None)
        navigation = action in {"help", "menu"}
        selected = graph_month(arg) if action == "graph" else None
        view = dialog_owner.pending or {}
        if action == "graph" and (
            selected is None or view.get("operation") != "graph_view"
            or view.get("service_id") != service_id or view.get("month") != arg
        ):
            await _answer_callback(callback, "⚠️ Выберите месяц в графике заново.")
            return
        if (
            (source_id is not None and (navigation or selected or dialog_owner.screen is not None)
             and source_id != dialog_owner.screen)
            or (navigation and arg != "-" and graph_month(arg) is None)
        ):
            await _answer_callback(callback, "⚠️ Откройте экран загрузки заново.")
            return

        def owns_dialog():
            return owns_plan_screen(actor_id, dialog_owner)

        async def return_from_load(notice):
            if selected:
                await show_month_graph(message, actor_id, service_id, month=selected, notice=notice)
            else:
                await show_excel_schedule(message, actor_id, service, notice, owns_screen=owns_dialog)

        await _answer_callback(callback)
        await clean_previous_menu(message, debug)
        if not owns_dialog():
            return
        try:
            if action == "help":
                await _send_dialog(
                    message,
                    f"❓ {service_label(service)} › График › Загрузить с диска › Справка\n\n"
                    "Проверьте график с листа Excel. После подтверждения "
                    "бот использует его для напоминаний и замен.\n\n"
                    "«Текстом» и «Картинкой» открывают предпросмотр перед отправкой в чат. "
                    "«У кого нет тг» открывает сверку привязок.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="⬅️ Назад", callback_data=f"xls:menu:{service_id}:{arg}"),
                    ]]),
                    _dialog_guard=owns_dialog,
                )
                return
            if action == "menu":
                publication_month = f"{arg[:4]}-{arg[4:]}" if arg != "-" else None
                await show_excel_schedule(
                    message, actor_id, service, publication_month=publication_month,
                    owns_screen=owns_dialog,
                )
                return
            if action in {"load", "graph"} and re.fullmatch(r"\d{6}", arg):
                if not await clean_and_clear_pending_actor(actor_id, owns_screen=owns_dialog):
                    return
                dialog_owner.pending = None
                year, month = int(arg[:4]), int(arg[4:])
                loader = getattr(context, "load_upcoming_service_events", None)
                if not 1 <= month <= 12 or loader is None:
                    raise ValueError("Загрузка графика недоступна.")
                key = f"{year:04d}-{month:02d}"
                token = secrets.token_urlsafe(6)
                pending = {
                    "operation": "excel_import", "service_id": service_id,
                    "replacements": registry.schedule_replacement_version(service_id),
                    "month": key, "token": token, "from_graph": selected is not None,
                    "version": plan_version(registry.get_schedule_plan(service_id, key)),
                }
                pending_inputs[actor_id] = pending
                dialog_owner.pending = pending
                progress = await _send_dialog(
                    message,
                    f"⏳ {service_label(service)}: читаю лист "
                    f"«{month_title(year, month)}»…",
                    parse_mode=None, _dialog_guard=owns_dialog,
                )
                if progress is None:
                    return
                dialog_owner.screen = progress.message_id
                first = date(year, month, 1)
                if not owns_dialog():
                    return
                source: dict[str, str] = {}
                try:
                    # Среда перед первым воскресеньем — в прошлом месяце,
                    # «вс +1» последнего воскресенья — уже в следующем.
                    events = await loader(
                        force=True, since=first - timedelta(days=6),
                        until=month_end(year, month) + timedelta(days=6),
                        with_replacements=False, excel_only=True,
                        source_out=source, excel_candidate=True, required_month=first,
                    )
                except Exception:  # noqa: BLE001 — показать и не упасть
                    debug.exception("Не удалось прочитать график Excel")
                    if not owns_dialog():
                        return
                    pending_inputs.pop(actor_id, None)
                    dialog_owner.pending = None
                    await return_from_load(
                        "⚠️ Не удалось прочитать лист месяца — проверьте "
                        "файл и попробуйте снова.",
                    )
                    return
                if not owns_dialog():
                    return
                if not is_service_admin(actor_id, service_id):
                    pending_inputs.pop(actor_id, None)
                    dialog_owner.pending = None
                    raise PermissionError("Недостаточно прав.")
                pending["catalog"] = registry.list_service_tasks(service_id)
                loaded = schedule_plan.excel_plan(
                    registry, service_id, year, month, events, discover_tasks=True,
                )
                missing_notice = ""
                if loaded["missing_dates"]:
                    missing = ", ".join(
                        date.fromisoformat(day).strftime("%d.%m.%Y")
                        for day in loaded["missing_dates"]
                    )
                    missing_notice = (
                        "⚠️ В Excel не найдены ожидаемые даты служения: "
                        f"{missing}. Проверьте заголовки дат в колонке "
                        f"«{service_label(service)}» на листе «{month_title(year, month)}»."
                    )
                if not any(
                    people for tasks in loaded["slots"].values()
                    for people in tasks.values()
                ):
                    pending_inputs.pop(actor_id, None)
                    dialog_owner.pending = None
                    await return_from_load(
                        f"⚠️ На листе «{month_title(year, month)}» для "
                        "служения нет назначений."
                        + (f"\n\n{missing_notice}" if missing_notice else ""),
                    )
                    return
                changes = registry.excel_roster_changes(
                    service_id, loaded["new_tasks"], loaded["roster_assignments"],
                )
                pending["roster_changes"] = changes
                pending["loaded"] = loaded
                pending["candidate_version"] = source.get("digest")
                people = registry.readiness_people(service_id)
                preview = {
                    "service_id": service_id, "month": key,
                    "dates": loaded["dates"], "tasks": loaded["tasks"],
                    "slots": loaded["slots"], "days": loaded["days"],
                }
                # The candidate workbook has not updated the saved reference data yet.
                preview = schedule_plan.visible_schedule(registry, preview, notes_by_day=loaded["schedule_notes"])
                # Discovered roles have no display settings until the import is confirmed.
                preview["schedule_labels"].update(normalized_name(task) for task in loaded["new_tasks"])
                lines = [
                    f"📥 {service_label(service)} · график из Excel · "
                    f"{month_title(year, month)}",
                    *schedule_plan.excel_preview_lines(
                        preview, people, **schedule_display_options(registry, service_id),
                    ),
                ]
                if missing_notice:
                    lines += ["", missing_notice]
                if loaded["unbound"]:
                    lines += ["", "⚪ Не привязаны к Telegram (напоминание "
                              "не получат): " + ", ".join(loaded["unbound"])]
                if loaded["skipped"]:
                    lines += ["", "⚠️ Не воскресенье — пропущено в графике "
                              "(задайте задаче «📅 Дни задач»): "
                              + ", ".join(loaded["skipped"])]
                    if changes:
                        lines.append("Изменения справочника в списке ниже сохранятся при подтверждении.")
                current = registry.get_schedule_plan(service_id, key)
                # Версия графика месяца на момент предпросмотра: если его
                # успели поправить или утвердить — подтвердить нельзя.
                if current is not None and current["source"] != "excel":
                    lines += ["", (
                        "⚠️ Утверждённый график по опросу будет заменён."
                        if current["approved"] is not None else
                        "⚠️ Черновик графика по опросу будет заменён."
                    ) + " Вернуть — «🔄 Пересчитать» в «📅 График»."]
                lines += ["", "«✅ Подтвердить» — этот график станет итоговым "
                          "в боте: по нему напоминания и замены."]
                lines += ["", *approval_details(registry, service, preview, current)]
                lines += excel_roster_lines(changes)
                rows = [[
                    InlineKeyboardButton(
                        text="✅ Подтвердить график и изменения" if changes else "✅ Подтвердить",
                        callback_data=f"xls:ok:{service_id}:{token}",
                    ),
                    InlineKeyboardButton(
                        text="⬅️ К загрузке графика" if changes and not selected else "❌ Отмена",
                        callback_data=f"xls:no:{service_id}:{token}",
                    ),
                ]]
                if changes:
                    rows = [[button] for button in rows[0]]
                if pending_inputs.get(actor_id) is pending:
                    await _send_dialog(
                        message, "\n".join(lines), parse_mode=None,
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                        _dialog_keep_rows=bool(changes), _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
                        _dialog_guard=owns_dialog,
                    )
                return
            pending = pending_inputs.get(actor_id)
            if (
                action not in {"ok", "warnok", "no"} or pending is None
                or pending.get("operation") != "excel_import"
                or pending.get("service_id") != service_id
                or pending.get("token") != arg
            ):
                await show_excel_schedule(
                    message, actor_id, service, "⚠️ Этот экран уже устарел.",
                    owns_screen=owns_dialog,
                )
                return
            if pending.get("from_graph"):
                selected = date.fromisoformat(pending["month"] + "-01")
            if action == "no":
                pending_inputs.pop(actor_id, None)
                dialog_owner.pending = None
                await return_from_load("↩️ Загрузка отменена.")
                return
            loaded = pending["loaded"]
            changes = pending["roster_changes"]
            async with readiness.service_lock(service_id):
                if not owns_dialog() or pending.get("token") != arg:
                    return
                candidate_version = getattr(context, "schedule_candidate_version", None)
                if candidate_version is not None and (
                    candidate_version() != pending.get("candidate_version")
                ):
                    raise ValueError(
                        "Excel изменился после предпросмотра — загрузите график заново."
                    )
                if plan_version(registry.get_schedule_plan(
                    service_id, pending["month"]
                )) != pending.get("version"):
                    raise ValueError(
                        "График месяца изменился после предпросмотра — "
                        "загрузите Excel заново."
                    )
                # Фактический день каждого — для интервалов следующего
                # месяца (как снимок при публикации).
                people = registry.readiness_people(service_id)
                offsets = schedule_plan.served_offsets(
                    {**loaded, "service_id": service_id},
                    people,
                )
                approved_days = schedule_plan.approved_slot_days(
                    {**loaded, "service_id": service_id},
                    people,
                )
                task_warnings = registry.task_assignment_warnings(
                    service_id, loaded["slots"], tasks=loaded["tasks"],
                    complete=True, month=pending["month"], days=loaded["days"],
                    approved_slot_days=approved_days, excel_roster_changes=changes, reuse_approved=False,
                )
                candidate = {**(registry.get_schedule_plan(service_id, pending["month"]) or {}),
                             **loaded, "service_id": service_id, "month": pending["month"]}
                candidate.setdefault("approved", None)
                together = together_approval.check_plan(registry, candidate)
                warnings = task_warnings + list(together.warnings)
                confirmed = (action == "warnok" and pending.get("warnings") == warnings
                             and pending.get("together_revision") == together.revisions)
                acknowledged = task_warnings if confirmed else None
                if warnings and acknowledged is None:
                    token = secrets.token_urlsafe(6)
                    pending.update(token=token, warnings=warnings, together_revision=together.revisions)
                    lines = [
                        "⚠️ График из Excel требует внимания", "",
                        *warnings, "",
                        "Ответственные сохранятся как в Excel. "
                        "Утвердить график с этими предупреждениями?",
                    ]
                    lines += excel_roster_lines(changes)
                    rows = [
                        [InlineKeyboardButton(
                            text=("⚠️ Утвердить с предупреждениями и обновить справочник"
                                  if changes else "⚠️ Утвердить с предупреждениями"),
                            callback_data=f"xls:warnok:{service_id}:{token}",
                        )],
                        [InlineKeyboardButton(
                            text="❌ Отмена" if selected else "⬅️ К загрузке графика",
                            callback_data=f"xls:no:{service_id}:{token}",
                        )],
                    ]
                    if pending_inputs.get(actor_id) is pending:
                        await _send_dialog(
                            message, "\n".join(lines), parse_mode=None,
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                            _dialog_keep_rows=True, _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
                            _dialog_guard=owns_dialog,
                        )
                    return
                registry.import_excel_plan(
                    actor_id, service_id, pending["month"],
                    dates=loaded["dates"], tasks=loaded["tasks"],
                    slots=loaded["slots"], days=loaded["days"],
                    served_offsets=offsets,
                    approved_slot_days=approved_days,
                    expected_version=pending["version"],
                    expected_replacements=pending["replacements"],
                    acknowledged_warnings=acknowledged,
                    excel_new_tasks=loaded["new_tasks"],
                    excel_roster_assignments=loaded["roster_assignments"],
                    excel_schedule_notes=loaded["schedule_notes"],
                    expected_roster_changes=changes, expected_catalog=pending["catalog"],
                    expected_together=together.revisions,
                )
                pending_inputs.pop(actor_id, None)
                dialog_owner.pending = None
            year, month = map(int, pending["month"].split("-"))
            await show_excel_schedule(
                message, actor_id, registry.get_service(service_id),
                f"✅ График из Excel на {month_title(year, month)} утверждён. "
                "В чат ничего не отправлено."
                + "\n".join(excel_roster_lines(changes, applied=True)),
                publication_month=pending["month"], owns_screen=owns_dialog,
            )
        except (PermissionError, ValueError) as exc:
            await _send_dialog(
                message, _status_text(str(exc), "❌")
                + "\n\nЗагрузите исправленный график заново.",
                _dialog_guard=owns_dialog,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    readiness_button("⬅️ К графику", "month", service_id, f"{selected:%Y%m}.0")
                    if selected else InlineKeyboardButton(
                        text="⬅️ К загрузке графика",
                        callback_data=f"service:service_excel:{service_id}",
                    ),
                ]]),
                parse_mode=None,
            )
        except sqlite3.Error:
            debug.exception("Не удалось сохранить график из Excel")
            await _send_dialog(
                message,
                "❌ Ошибка базы данных. Загрузите график заново и повторите.",
                _dialog_guard=owns_dialog,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    readiness_button("⬅️ К графику", "month", service_id, f"{selected:%Y%m}.0")
                    if selected else InlineKeyboardButton(
                        text="⬅️ К загрузке графика",
                        callback_data=f"service:service_excel:{service_id}",
                    ),
                ]]),
                parse_mode=None,
            )

    @admin_router.callback_query(F.data.startswith(("svc_tasks:", "ht:")))
    async def on_service_tasks(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback)
            return
        actor_id = callback.from_user.id
        registry = service_registry()
        parts = callback.data.split(":")
        action, service_id = (parts[1], parts[2]) if len(parts) >= 3 else ("", "")
        if parts[0] == "ht" and (action != "open" or not current_refreshed_card(callback, service_id)):
            await _answer_callback(callback, "⚠️ Карточка устарела. Откройте /services.")
            return
        try:
            if registry is None or not is_service_admin(actor_id, service_id):
                await _answer_callback(callback, "❌ Недостаточно прав.")
                return
            if action == "open" and len(parts) == 3:
                # Карточка служения не хранится в pending — убрать её здесь,
                # иначе под экраном задач остаётся старая карточка.
                await clean_previous_menu(callback.message, debug)
                card = last_service_cards.get((actor_id, service_id))
                message_id = getattr(callback.message, "message_id", None)
                if card is not None and message_id in card[1]:
                    # Длинная карточка — несколько сообщений.
                    last_service_cards.pop((actor_id, service_id), None)
                    for card_message_id in card[1]:
                        if card_message_id != message_id:
                            await clean_previous_menu_by_id(
                                context.bot, card[0], card_message_id, debug
                            )
                previous = pending_inputs.get(actor_id)
                if previous is not None and previous.get(
                    "menu_message_id"
                ) == getattr(callback.message, "message_id", None):
                    previous.pop("menu_message_id", None)
                await show_service_tasks(callback.message, actor_id, service_id)
                await _answer_callback(callback)
                return
            pending = pending_inputs.get(actor_id)
            session_id = parts[-1]
            if (
                pending is None
                or pending.get("operation") != "service_tasks"
                or pending.get("service_id") != service_id
                or pending.get("session_id") != session_id
            ):
                await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                return
            task_ids = pending.get("task_ids", {})
            if task_ids and task_ids != {
                item["position"]: int(item["key"]) for item in registry.task_picker_rows(service_id)
                if "key" in item
            }:
                raise ValueError("Список задач изменился. Откройте его заново.")
            if action == "help" and len(parts) == 4:
                await _send_dialog(
                    callback.message,
                    "❓ Задачи служения\n\nВыберите задачу для настройки дня, "
                    "команды и напоминаний. «В одну неделю» связывает задачи. "
                    "Участников можно изменить в разделе «Команда».",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(
                            text="⬅️ К задачам",
                            callback_data=f"svc_tasks:open:{service_id}",
                        )
                    ]]), parse_mode=None,
                )
                await _answer_callback(callback)
                return
            if action in {"label", "cardhelp"}:
                if len(parts) != (6 if action == "label" else 5):
                    raise ValueError("Некорректная кнопка — откройте задачу заново.")
                position = int(parts[3])
                allowed_steps = {"task_card", "task_day"} if action == "cardhelp" else {"task_card"}
                if pending.get("step") not in allowed_steps or pending.get("task_position") != position:
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                if action == "cardhelp":
                    pending["step"] = "task_card_help"
                    await _send_dialog(
                        callback.message,
                        "❓ Настройки задачи\n\n"
                        "«Обозначать» показывает название задачи в тексте и PNG графика "
                        "и групповых напоминаниях Telegram и MAX, "
                        "а для единственной задачи — также в заголовке личного напоминания. "
                        "Назначенные люди и даты видны при любом значении. "
                        "«Связь» задаёт обязанности внутри смены, "
                        "«Тексты» открывает напоминания и шаблоны.",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(
                                text="⬅️ К задаче",
                                callback_data=f"svc_tasks:card:{service_id}:{position}:{session_id}",
                            )
                        ]]), parse_mode=None,
                    )
                else:
                    if parts[4] not in {"0", "1"}:
                        raise ValueError("Для подписи задачи выберите «да» или «нет».")
                    task = next(
                        (item for item in registry.list_service_tasks(service_id)
                         if item["position"] == position), None,
                    )
                    if task is None:
                        raise ValueError("Задача больше не существует.")
                    show_label = parts[4] == "1"
                    registry.set_service_task_schedule_label(
                        actor_id, service_id, task["name"], show_label, issue_id=task_ids.get(task["position"]),
                    )
                    pending["session_id"] = secrets.token_urlsafe(9)
                    await show_service_task_card(
                        callback.message, actor_id, service_id,
                        {**task, "show_schedule_label": show_label},
                    )
                await _answer_callback(callback)
                return
            if action in {"team", "tset"}:
                if len(parts) != (5 if action == "team" else 7):
                    raise ValueError("Некорректная кнопка — откройте задачу заново.")
                position = int(parts[3])
                expected = "task_card" if action == "team" else "task_team"
                if pending.get("step") != expected or pending.get("task_position") != position:
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                task = next(
                    (item for item in registry.list_service_tasks(service_id)
                     if item["position"] == position), None,
                )
                if task is None:
                    raise ValueError("Задача больше не существует.")
                if action == "tset":
                    low, high = int(parts[4]), int(parts[5])
                    registry.set_service_task_people_needed(
                        actor_id, service_id, task["name"], low, high, issue_id=task_ids.get(task["position"]),
                    )
                    task = next(
                        item for item in registry.list_service_tasks(service_id)
                        if item["position"] == position
                    )
                    await show_service_task_card(callback.message, actor_id, service_id, task)
                else:
                    pending["step"] = "task_team"
                    buttons = [InlineKeyboardButton(
                        text=("✅ " if (low, high) == (
                            task["people_needed"], task["people_max"]
                        ) else "👥 ") + (str(low) if low == high else f"{low}–{high}"),
                        callback_data=(
                            f"svc_tasks:tset:{service_id}:{position}:{low}:{high}:{session_id}"
                        ),
                    ) for low, high in PEOPLE_CHOICES]
                    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
                    rows.append([InlineKeyboardButton(
                        text="⬅️ К задаче",
                        callback_data=f"svc_tasks:card:{service_id}:{position}:{session_id}",
                    )])
                    await _send_dialog(
                        callback.message,
                        f"👥 {task['name']}\n\nСколько человек нужно на день служения?",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                        _dialog_keep_rows=True, parse_mode=None,
                    )
                await _answer_callback(callback)
                return
            if action == "pick_notify" and len(parts) == 4:
                if pending.get("step") != "reminder_choice":
                    await _answer_callback(
                        callback, "⚠️ Этот экран уже устарел."
                    )
                    return
                await show_service_reminder_tasks(
                    callback.message, service_id, session_id
                )
                await _answer_callback(callback)
                return
            if action in {"dep", "danchor", "dpage", "dmode", "dflip", "dsave", "dclear", "dback"}:
                if len(parts) != (5 if action in {"danchor", "dpage", "dmode"} else 4):
                    raise ValueError("Некорректная кнопка — откройте задачу заново.")
                expected = "task_card" if action == "dep" else "task_dependency"
                if pending.get("step") != expected:
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                tasks = registry.list_service_tasks(service_id)
                task = next((item for item in tasks if item["position"] == pending.get("task_position")), None)
                if task is None:
                    raise ValueError("Задача больше не существует.")
                if action == "dep":
                    pending["dependency"] = dependency_editor.start(task["name"], tasks)
                elif action != "dback":
                    state = pending["dependency"]
                    if task["name"] != state["name"]:
                        raise ValueError("Задача изменилась. Откройте настройки заново.")
                    dependency_editor.apply(state, action, parts[3], tasks)
                    if action in {"dsave", "dclear"}:
                        dependency_editor.save(registry, actor_id, service_id, state, action == "dclear")
                if action in {"dsave", "dclear", "dback"}:
                    task = next(item for item in registry.list_service_tasks(service_id)
                                if item["name"] == task["name"])
                    pending["session_id"] = secrets.token_urlsafe(9)
                    await show_service_task_card(callback.message, actor_id, service_id, task)
                else:
                    await show_task_dependency(callback.message, actor_id, service_id)
                await _answer_callback(callback)
                return
            if action in {"level", "lset"}:
                if len(parts) != (5 if action == "level" else 6):
                    raise ValueError("Некорректная кнопка — откройте задачу заново.")
                position = int(parts[3])
                task = next(
                    (
                        item for item in registry.list_service_tasks(service_id)
                        if item["position"] == position
                    ),
                    None,
                )
                expected_step = (
                    "task_card" if action == "level" else "task_difficulty"
                )
                if (
                    task is None
                    or pending.get("step") != expected_step
                    or pending.get("task_position") != position
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                if action == "level":
                    await show_task_difficulty(
                        callback.message, actor_id, service_id, task
                    )
                else:
                    difficulty = int(parts[4])
                    registry.set_service_task_difficulty(
                        actor_id, service_id, task["name"], difficulty, issue_id=task_ids.get(task["position"])
                    )
                    task = next(
                        item for item in registry.list_service_tasks(service_id)
                        if item["name"] == task["name"]
                    )
                    await show_service_task_card(
                        callback.message, actor_id, service_id, task
                    )
                await _answer_callback(callback)
                return
            if action in {
                "card", "notify", "pick_notify", "tog"
            } and len(parts) == 5:
                task = None
                if parts[3] != "s":
                    position = int(parts[3])
                    task = next(
                        (
                            item for item in registry.list_service_tasks(service_id)
                            if item["position"] == position
                        ),
                        None,
                    )
                    if task is None:
                        raise ValueError("Задача больше не существует.")
                if action == "card":
                    card_steps = {
                        "task_difficulty", "task_team", "task_day",
                        "task_day_single", "task_day_period", "task_card_help",
                    }
                    if (
                        pending.get("step") not in card_steps | {"tasks"}
                        or pending.get("step") in card_steps
                        and pending.get("task_position") != task["position"]
                    ):
                        await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                        return
                    await show_service_task_card(
                        callback.message, actor_id, service_id, task
                    )
                    await _answer_callback(callback)
                    return
                expected_step = "task_card" if task else "tasks"
                if (
                    pending.get("step") == "reminder_choice"
                    and action in {"notify", "pick_notify"}
                ):
                    expected_step = "reminder_choice"
                if (
                    pending.get("step") != expected_step
                    or (
                        task
                        and expected_step == "task_card"
                        and pending.get("task_position") != task["position"]
                    )
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                if action in {"notify", "pick_notify"}:
                    if task and not task["enabled"]:
                        await _answer_callback(
                            callback, "⚠️ Сначала включите задачу."
                        )
                        return
                    service = registry.get_service(service_id)
                    await clean_and_clear_pending_actor(actor_id)
                    await ask_for_service_parameters(
                        callback.message, actor_id, "service_notify",
                        service_id, service_label(service),
                        notify_task=task["name"] if task else None,
                        notify_issue_id=task_ids.get(task["position"]) if task else None,
                        notify_scoped=True,
                    )
                    await _answer_callback(callback)
                    return
                if task is None:
                    raise ValueError("Выберите задачу для изменения.")
                registry.set_service_task_enabled(
                    actor_id, service_id, task["name"], not task["enabled"], issue_id=task_ids.get(task["position"])
                )
                # Выключение задачи могло выключить её напоминания.
                refresh = getattr(context, "refresh_service_reminder_jobs", None)
                if callable(refresh):
                    await refresh()
                await show_service_tasks(
                    callback.message, actor_id, service_id,
                    f"✅ «{task['name']}» "
                    f"{'выключена' if task['enabled'] else 'включена'}",
                )
            elif action == "days" and len(parts) == 4:
                await show_task_days(callback.message, service_id, session_id)
            elif action == "week" and len(parts) == 4:
                await show_task_week(callback.message, service_id, session_id)
            elif action == "wtog" and len(parts) == 5:
                position = int(parts[3])
                task = next(
                    (
                        item for item in registry.list_service_tasks(service_id)
                        if item["position"] == position
                    ),
                    None,
                )
                if task is None:
                    raise ValueError("Задача больше не существует.")
                registry.set_service_task_same_week(
                    actor_id, service_id, task["name"], not task["same_week"], issue_id=task_ids.get(task["position"])
                )
                await show_task_week(
                    callback.message, service_id, session_id,
                    f"✅ «{task['name']}» "
                    + ("не в связке" if task["same_week"] else "в связке 🔗"),
                )
            elif action in {"drange", "dwindow"} and len(parts) in {5, 6, 7}:
                position = int(parts[3])
                task = next(
                    (item for item in registry.list_service_tasks(service_id)
                     if item["position"] == position), None,
                )
                expected_step = (
                    "task_day" if action == "drange" and len(parts) == 5
                    else "task_day_period"
                )
                if (
                    task is None or pending.get("step") != expected_step
                    or pending.get("task_position") != position
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                if action == "dwindow" and len(parts) == 7:
                    window = (int(parts[4]), int(parts[5]))
                    if window not in DAY_WINDOWS:
                        raise ValueError("Неизвестный период.")
                    registry.set_service_task_window(
                        actor_id, service_id, task["name"], *window,
                    )
                    task = next(
                        item for item in registry.list_service_tasks(service_id)
                        if item["position"] == position
                    )
                    await show_service_task_card(callback.message, actor_id, service_id, task)
                elif action == "drange" and len(parts) in {5, 6}:
                    if len(registry.list_service_tasks(service_id)) != 1:
                        raise ValueError("Период доступен для единственной задачи служения.")
                    page = int(parts[4]) if len(parts) == 6 else 0
                    windows = list(DAY_WINDOWS.items())
                    if not 0 <= page <= (len(windows) - 1) // 3:
                        raise ValueError("Неизвестная страница.")
                    rows = [[InlineKeyboardButton(
                        text=label,
                        callback_data=f"svc_tasks:dwindow:{service_id}:{position}:{low}:{high}:{session_id}",
                    )] for (low, high), label in windows[page * 3:page * 3 + 3]]
                    navigation = []
                    if page:
                        navigation.append(InlineKeyboardButton(
                            text="⬅️", callback_data=f"svc_tasks:drange:{service_id}:{position}:{page - 1}:{session_id}",
                        ))
                    if (page + 1) * 3 < len(windows):
                        navigation.append(InlineKeyboardButton(
                            text="➡️", callback_data=f"svc_tasks:drange:{service_id}:{position}:{page + 1}:{session_id}",
                        ))
                    if navigation:
                        rows.append(navigation)
                    rows.append([InlineKeyboardButton(
                        text="⬅️ К задаче",
                        callback_data=f"svc_tasks:card:{service_id}:{position}:{session_id}",
                    )])
                    pending["step"] = "task_day_period"
                    await _send_dialog(
                        callback.message,
                        f"📅 {registry.get_service(service_id)['name'].upper()} › Задачи › {task['name']} › Период\n"
                        "Выберите период выполнения. Индивидуальный день участника заменяет период, но не конкретный день задачи.",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                        _dialog_keep_rows=True,
                        _dialog_keyboard_limit=sum(len(row) for row in rows),
                        parse_mode=None,
                    )
                else:
                    raise ValueError("Некорректная команда.")
                await _answer_callback(callback)
                return
            elif action in {"dpick", "dsingle", "dset"} and len(parts) in {5, 6}:
                position = int(parts[3])
                task = next(
                    (
                        item for item in registry.list_service_tasks(service_id)
                        if item["position"] == position
                    ),
                    None,
                )
                if task is None:
                    raise ValueError("Задача больше не существует.")
                allowed_steps = {
                    "dpick": {"tasks", "task_card"},
                    "dsingle": {"task_day"},
                    "dset": {"tasks", "task_day_single"},
                }[action]
                if (
                    pending.get("step") not in allowed_steps
                    or (
                        pending.get("step") != "tasks"
                        and pending.get("task_position") != position
                    )
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                if action == "dset" and len(parts) == 6:
                    offset = None if parts[4] == "n" else int(parts[4])
                    registry.set_service_task_day(
                        actor_id, service_id, task["name"], offset, issue_id=task_ids.get(task["position"])
                    )
                    if pending.get("step") == "task_day_single":
                        task = next(
                            item for item in registry.list_service_tasks(service_id)
                            if item["position"] == position
                        )
                        await show_service_task_card(
                            callback.message, actor_id, service_id, task,
                        )
                    else:
                        await show_task_days(
                            callback.message, service_id, session_id,
                            f"✅ «{task['name']}»: " + (
                                member_day_label(offset) if offset is not None
                                else "дни служения"
                            ),
                        )
                elif action in {"dpick", "dsingle"} and len(parts) == 5:
                    from_card = (
                        pending.get("step") == "task_card"
                        and pending.get("task_position") == position
                    )
                    if from_card:
                        pending["step"] = "task_day"
                    if (
                        from_card and action == "dpick"
                        and len(registry.list_service_tasks(service_id)) == 1
                    ):
                        settings = registry.get_readiness_settings(service_id)
                        window = (settings["day_from"], settings["day_to"])
                        execution = (
                            member_day_label(task["day_offset"])
                            if task["day_offset"] is not None
                            else DAY_WINDOWS.get(window, str(window))
                        )
                        await _send_dialog(
                            callback.message,
                            f"📅 {registry.get_service(service_id)['name'].upper()} › Задачи › "
                            f"{task['name']} › День\n\n"
                            f"Выполнение: {execution}.\n"
                            "Индивидуальный день участника заменяет период, но не конкретный день задачи.",
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                                [InlineKeyboardButton(
                                    text="Конкретный день",
                                    callback_data=f"svc_tasks:dsingle:{service_id}:{position}:{session_id}",
                                ), InlineKeyboardButton(
                                    text="Период",
                                    callback_data=f"svc_tasks:drange:{service_id}:{position}:{session_id}",
                                )],
                                [InlineKeyboardButton(
                                    text="⬅️ К задаче",
                                    callback_data=f"svc_tasks:card:{service_id}:{position}:{session_id}",
                                ), InlineKeyboardButton(
                                    text="❓ Справка",
                                    callback_data=f"svc_tasks:cardhelp:{service_id}:{position}:{session_id}",
                                )],
                            ]),
                            _dialog_keep_rows=True, _dialog_keyboard_limit=4,
                            parse_mode=None,
                        )
                        await _answer_callback(callback)
                        return
                    from_card = from_card or action == "dsingle"
                    if from_card:
                        pending["step"] = "task_day_single"
                    current = task["day_offset"]
                    buttons = [
                        InlineKeyboardButton(
                            text=(
                                f"{'✅' if offset == current else '📅'} "
                                f"{member_day_label(offset)}"
                            ),
                            callback_data=(
                                f"svc_tasks:dset:{service_id}:{position}:"
                                f"{offset}:{session_id}"
                            ),
                        )
                        for offset in MEMBER_DAYS
                    ]
                    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
                    rows.append([InlineKeyboardButton(
                        text=(
                            f"{'✅' if current is None else '↩️'} "
                            "Дни служения"
                        ),
                        callback_data=(
                            f"svc_tasks:dset:{service_id}:{position}:n:"
                            f"{session_id}"
                        ),
                    )])
                    rows.append([InlineKeyboardButton(
                        text="⬅️ К задаче" if from_card else "⬅️ К дням задач",
                        callback_data=(f"svc_tasks:card:{service_id}:{position}:{session_id}"
                        if from_card else (
                            f"svc_tasks:days:{service_id}:{session_id}"
                        )),
                    )])
                    await _send_dialog(
                        callback.message,
                        f"📅 {task_emoji(task['name'])} {task['name']}\n\n"
                        "В какой день недели выполняется задача относительно "
                        "воскресенья графика? Например, спевка в среду — "
                        "«ср (вс −4)». «Дни служения» — как в разделе "
                        "«📅 График».",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                        _dialog_keep_rows=True,
                        _dialog_keyboard_limit=sum(len(row) for row in rows),
                        parse_mode=None,
                    )
                else:
                    await _answer_callback(callback, "⚠️ Неизвестное действие.")
                    return
            elif action == "add" and len(parts) == 4:
                pending["step"] = "add_task"
                await _send_dialog(
                    callback.message,
                    "ℹ️ Введите название новой задачи (до 60 символов).",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(
                            text="⬅️ Назад без изменения",
                            callback_data=f"svc_tasks:open:{service_id}",
                        )
                    ]]),
                    parse_mode=None,
                )
            else:
                await _answer_callback(callback, "⚠️ Неизвестное действие.")
                return
        except (PermissionError, ValueError) as exc:
            await _answer_callback(callback, _status_text(str(exc), "⚠️"))
            return
        except sqlite3.Error:
            debug.exception("Не удалось изменить задачи служения")
            await _answer_callback(callback, "❌ Ошибка базы данных.")
            return
        await _answer_callback(callback)

    async def refresh_group_reminder_jobs() -> None:
        refresh = getattr(context, "refresh_service_reminder_jobs", None)
        if callable(refresh):
            await refresh()

    async def ask_new_group_reminder_step(
        message: Message, pending: dict, step: str
    ) -> None:
        """Show the next step of adding a group reminder."""
        service_id = pending["service_id"]
        session_id = pending["session_id"]
        pending["step"] = step
        draft = pending["group_reminder_draft"]
        if step == "group_reminder_new_days":
            anchor = (
                f"дня задачи «{draft['task']}»" if draft.get("task")
                else "воскресенья"
            )
            if not draft.get("task"):
                registry = service_registry()
                if registry is not None:
                    today = datetime.now(context.timezone).date()
                    sunday = today + timedelta(days=(6 - today.weekday()) % 7)
                    for weeks in range(6):
                        if schedule_plan.approved_range_week(
                            registry,
                            service_id,
                            sunday + timedelta(days=7 * weeks),
                        ) is not None:
                            anchor = "начала периода"
                            break
            text = (
                "➕ Новое напоминание · шаг 1 из 3\n\n"
                f"📅 За сколько дней до {anchor} отправить?\n"
                "ℹ️ Введите число от 0 до 6 (0 — в день служения)."
            )
            markup = notification_edit_controls(service_id, session_id)
        elif step == "group_reminder_new_time":
            text = (
                "➕ Новое напоминание · шаг 2 из 3\n\n"
                "📅 Срок: "
                + (
                    "в день служения" if draft["days"] == 0
                    else f"за {draft['days']} дн."
                )
                + "\n"
                "🕒 Введите время отправки в формате ЧЧ:ММ (например, 18:00)."
            )
            markup = notification_edit_controls(service_id, session_id)
        else:
            text = (
                "➕ Новое напоминание · шаг 3 из 3\n\n"
                f"📅 Отправка: {_rule_label(draft['days'], draft['time'])}\n"
                "📝 Введите текст напоминания или используйте шаблон "
                "по умолчанию.\n"
                + template_fields_help(
                    GROUP_TEMPLATE_FIELDS if draft.get("task")
                    else GENERAL_GROUP_TEMPLATE_FIELDS
                )
            )
            markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="📝 Шаблон по умолчанию",
                            callback_data=(
                                f"group_reminder:new_default:{service_id}:"
                                f"{session_id}"
                            ),
                        )
                    ],
                    *notification_edit_controls(
                        service_id, session_id
                    ).inline_keyboard,
                ]
            )
        await _send_dialog(
            message, text, reply_markup=markup,
            _dialog_text_limit=TELEGRAM_TEXT_LIMIT, parse_mode=None,
        )

    def enabled_group_reminder_at(
        registry: Any,
        service_id: str,
        days: int,
        reminder_time: str,
        *,
        excluding_id: int | None = None,
        task: str | None = None,
        period: dict | None = None,
    ) -> dict | None:
        """Включённое напоминание служения с тем же сроком, временем и
        задачей, чей период пересекается с period (None — без периода)."""
        return next(
            (
                item
                for item in registry.list_group_reminders(service_id)
                if item["enabled"]
                and item["id"] != excluding_id
                and item["reminder_days"] == days
                and item["reminder_time"] == reminder_time
                and item.get("task") == task
                and periods_overlap(item, period or {})
            ),
            None,
        )

    async def finish_new_group_reminder(
        message: Message, actor_id: int, service_id: str
    ) -> None:
        """Save the drafted reminder or offer merging with a same-time one."""
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        if pending is None or registry is None:
            await _send_dialog(message, "Настройка устарела.", parse_mode=None)
            return
        draft = pending["group_reminder_draft"]
        target = enabled_group_reminder_at(
            registry, service_id, draft["days"], draft["time"],
            task=draft.get("task"),
        )
        if target is not None:
            await offer_group_reminder_merge(
                message,
                actor_id,
                service_id,
                target,
                days=draft["days"],
                time=draft["time"],
                body=draft["body"],
                source_id=None,
            )
            return
        # Совпадение только с выключенным напоминанием не дублирует отправку.
        reminder_id = registry.add_group_reminder(
            actor_id, service_id, draft["days"], draft["time"], draft["body"],
            task=draft.get("task"), issue_id=draft.get("issue_id"),
            allow_duplicate=True,
        )
        pending.pop("group_reminder_draft", None)
        await refresh_group_reminder_jobs()
        await enter_group_reminder_card(
            message, actor_id, service_id, reminder_id
        )

    async def offer_group_reminder_merge(
        message: Message,
        actor_id: int,
        service_id: str,
        target: dict,
        *,
        days: int,
        time: str,
        body: str | None,
        source_id: int | None,
        source_slot: tuple[int, str] | None = None,
        period: dict | None = None,
    ) -> None:
        """Offer to merge a reminder into an existing one with the same slot.

        source_id is None for a reminder that is being added and the id of an
        existing reminder whose schedule is being changed otherwise.
        """
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        service = registry.get_service(service_id) if registry else None
        if pending is None or service is None:
            await _send_dialog(message, "Настройка устарела.", parse_mode=None)
            return
        existing_text = registry.resolve_group_text(target, service)
        # Объединяются только напоминания одной задачи: текст источника
        # без своего тела — шаблон этой задачи (или служения для общих).
        new_text = registry.resolve_group_text(
            {"body": body, "task": target.get("task")}, service
        )
        same_text = existing_text.strip() == new_text.strip()
        ttl_note = (
            "\n\n🗑 После объединения сохранится срок жизни основного "
            f"напоминания: {group_reminder_ttl_text(target, service)}."
        )
        target_ttl = (
            target.get("ttl_hours")
            if target.get("ttl_hours") is not None
            else service.get("group_reminder_ttl_hours")
        )
        merged_body = (
            None if same_text
            else existing_text.rstrip() + "\n\n" + new_text.strip()
        )
        request_id = secrets.token_urlsafe(6)
        session_id = pending["session_id"]
        pending["step"] = "group_reminder_merge"
        pending["group_reminder_merge"] = {
            "target_id": target["id"],
            "target_slot": (target["reminder_days"], target["reminder_time"]),
            "target_ttl": target_ttl,
            "source_id": source_id,
            "source_slot": source_slot,
            "days": days,
            "time": time,
            "body": body,
            "task": target.get("task"),
            "issue_id": pending["group_reminder_draft"].get("issue_id") if source_id is None else None,
            "merged_body": merged_body,
            "request_id": request_id,
        }

        def merge_is_current() -> bool:
            active = pending_inputs.get(actor_id)
            return (
                active is pending
                and active.get("session_id") == session_id
                and active.get("step") == "group_reminder_merge"
                and (active.get("group_reminder_merge") or {}).get(
                    "request_id"
                ) == request_id
            )

        def merge_button(text: str, action: str) -> InlineKeyboardButton:
            return InlineKeyboardButton(
                text=text,
                callback_data=(
                    f"group_reminder:{action}:{service_id}:{request_id}:"
                    f"{session_id}"
                ),
            )

        slot = _rule_label(days, time)
        cancel_row = [merge_button("✖️ Отмена", "mrg_no")]
        period = period or {}
        if (target.get("active_from"), target.get("active_until")) != (
            period.get("active_from"), period.get("active_until")
        ):
            # Напоминания с разными периодами не объединяются (этап 4.2).
            today = datetime.now(context.timezone).date()
            await _send_dialog(
                message,
                f"⚠️ На «{slot}» уже есть напоминание с периодом "
                f"{period_text(target, today, registry)}.\n"
                f"Период этого напоминания: {period_text(period, today, registry)}.\n\n"
                "Напоминания с разными периодами не объединяются. Сохраните "
                "отдельно и задайте периоды в «🗓 Период» так, чтобы они не "
                "пересекались, — иначе в общие воскресенья уйдут оба.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [merge_button("➕ Отдельно", "mrg_sep")],
                    cancel_row,
                ]),
                parse_mode=None,
            )
            return
        if same_text:
            await _send_dialog(
                message,
                f"ℹ️ Напоминание «{slot}» с таким же текстом уже есть.\n\n"
                "Можно оставить одно напоминание или отправлять этот текст "
                "дважды отдельными сообщениями."
                f"{ttl_note}",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [
                        merge_button("🔗 Оставить одно", "mrg_ok"),
                        merge_button("➕ Отдельно", "mrg_sep"),
                    ],
                    cancel_row,
                ]),
                parse_mode=None,
            )
            return

        await _send_dialog(
            message,
            "⏳ Готовлю предпросмотр объединённого сообщения...",
            parse_mode=None,
        )
        result = None
        preview_loader = getattr(context, "get_group_reminder_preview", None)
        if callable(preview_loader):
            try:
                result = await preview_loader(target["id"], merged_body)
            except Exception:
                debug.exception(
                    "Не удалось подготовить предпросмотр объединения "
                    "групповых напоминаний"
                )
        if not merge_is_current():
            return

        header = (
            f"⚠️ На «{slot}» уже есть напоминание.\n"
            "Их можно объединить в одно сообщение"
        )
        too_long = False
        if result and result.get("has_data"):
            preview_text = result.get("text") or "⚪ Текст напоминания пуст."
            too_long = visible_units(preview_text) > TELEGRAM_TEXT_LIMIT
            preview_chunks = _telegram_text_chunks(preview_text, limit=3000)
            if len(preview_chunks) > 1:
                preview_text = preview_chunks[0] + "\n... (текст обрезан)"
            text = (
                f"{header}. Так оно будет выглядеть на {result['date']}:\n\n"
                "──────────────────\n\n"
                f"{preview_text}"
            )
        else:
            # Без графика итоговую длину не проверить — объединение
            # не предлагается, чтобы не сохранить неотправляемый текст.
            too_long = True
            reason = (
                result.get("error") if result and result.get("error")
                else "Не удалось загрузить график."
            )
            template_chunks = _telegram_text_chunks(merged_body, limit=3000)
            template_text = template_chunks[0] + (
                "\n... (текст обрезан)" if len(template_chunks) > 1 else ""
            )
            text = (
                f"{header}. Текст объединённого сообщения "
                "(поля в скобках заполнятся из графика):\n\n"
                "──────────────────\n\n"
                f"{template_text}\n\n"
                f"ℹ️ {reason}"
            )
        text += ttl_note
        rows = []
        if too_long and result and result.get("has_data"):
            text += (
                "\n\n⚠️ Объединённое сообщение длиннее лимита Telegram "
                "и не будет отправлено. Сохраните напоминания отдельно."
            )
        elif too_long:
            text += (
                "\n\n⚠️ Без графика нельзя проверить длину итогового "
                "сообщения, поэтому объединение сейчас недоступно. "
                "Попробуйте позже или сохраните отдельно."
            )
        else:
            rows.append([merge_button("🔗 Объединить", "mrg_ok")])
        rows.append([merge_button("➕ Отдельным сообщением", "mrg_sep")])
        rows.append(cancel_row)
        await _send_dialog(
            message,
            text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_text_limit=4096,
            parse_mode=None,
        )

    @admin_router.callback_query(F.data.startswith("group_reminder:"))
    async def on_group_reminder_action(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback)
            return
        parts = callback.data.split(":")
        if len(parts) not in {4, 5, 6}:
            await _answer_callback(callback, "⚠️ Настройка устарела.")
            return
        _, action, service_id, *tail = parts
        reminder_id = None
        ttl_target_id = None
        merge_token = None
        is_preview = action == "preview"
        if action in {"mrg_ok", "mrg_sep", "mrg_no"}:
            if len(tail) != 2:
                await _answer_callback(callback, "⚠️ Настройка устарела.")
                return
            merge_token, session_id = tail
        elif is_preview:
            if len(tail) != 2:
                await _answer_callback(callback, "⚠️ Настройка устарела.")
                return
            try:
                reminder_id = int(tail[0])
            except ValueError:
                await _answer_callback(callback, "⚠️ Некорректный идентификатор.")
                return
            session_id = tail[1]
        elif action == "ttl_pick":
            if len(tail) != 3:
                await _answer_callback(callback, "⚠️ Настройка устарела.")
                return
            try:
                ttl_target_id = int(tail[0])
                reminder_id = int(tail[1])
            except ValueError:
                await _answer_callback(callback, "⚠️ Некорректный идентификатор.")
                return
            session_id = tail[2]
        elif len(tail) == 2:
            try:
                reminder_id = int(tail[0])
            except ValueError:
                await _answer_callback(callback, "⚠️ Некорректный идентификатор.")
                return
            session_id = tail[1]
        else:
            session_id = tail[0]
        actor_id = callback.from_user.id
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        if (
            pending is None
            or pending.get("operation") != "service_notify"
            or pending.get("service_id") != service_id
            or pending.get("session_id") != session_id
            or registry is None
        ):
            await _answer_callback(
                callback, "⚠️ Настройка устарела. Запустите /service_notify заново."
            )
            return
        if action in {"task_menu", "toggle", "reset_text", "delete_prompt", "delete",
                      "edit_days", "edit_time", "edit_text"} and pending.get("reminder_id") != reminder_id:
            await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
            return
        if is_preview and (
            pending.get("step") != "group_reminder_card"
            or pending.get("reminder_id") != reminder_id
        ):
            await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
            return
        try:
            if not is_service_admin(actor_id, service_id):
                await _answer_callback(callback, "❌ Недостаточно прав.")
                return
        except sqlite3.Error:
            debug.exception("Не удалось проверить права на групповые напоминания")
            await _answer_callback(callback, "❌ Не удалось проверить права.")
            return

        async def refresh_jobs() -> None:
            refresh = getattr(context, "refresh_service_reminder_jobs", None)
            if callable(refresh):
                await refresh()

        callback_answered = False
        try:
            if action == "summary":
                if pending.get("step") != "reminder_menu":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                pending["step"] = "personal_summary"
                await show_personal_reminder_summary(
                    callback.message,
                    actor_id,
                    service_id,
                    f"group_reminder:summary_back:{service_id}:{session_id}",
                )
            elif action == "summary_back":
                if pending.get("step") != "personal_summary":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                pending["step"] = "reminder_menu"
                await show_reminder_rules_menu(
                    callback.message, actor_id, service_id
                )
            elif action == "ttl_default":
                if pending.get("step") != "reminder_menu":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                await show_group_reminder_ttl_default(
                    callback.message, actor_id, service_id
                )
            elif action == "ttl_default_back":
                if pending.get("step") != "group_reminder_ttl_default":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                await show_reminder_rules_menu(
                    callback.message, actor_id, service_id
                )
            elif action == "ttl_default_pick":
                if (
                    pending.get("step") != "group_reminder_ttl_default"
                    or reminder_id not in {0, 1, 6, 24, 47}
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                registry.set_group_reminder_default_ttl(
                    actor_id, service_id,
                    None if reminder_id == 0 else reminder_id,
                )
                await show_reminder_rules_menu(
                    callback.message, actor_id, service_id
                )
            elif action == "ttl_menu":
                if (
                    pending.get("step") != "group_reminder_card"
                    or reminder_id != pending.get("reminder_id")
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                await show_group_reminder_ttl(
                    callback.message, actor_id, service_id, reminder_id
                )
            elif action == "ttl_back":
                if (
                    pending.get("step") != "group_reminder_ttl"
                    or reminder_id != pending.get("ttl_reminder_id")
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                await enter_group_reminder_card(
                    callback.message, actor_id, service_id, reminder_id
                )
            elif action == "ttl_pick":
                reminder_ttl = (
                    None if reminder_id == 0 else reminder_id
                )
                target_id = pending.get("ttl_reminder_id")
                if (
                    pending.get("step") != "group_reminder_ttl"
                    or target_id is None
                    or ttl_target_id != target_id
                    or reminder_id not in {0, 1, 6, 24, 47}
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                registry.set_group_reminder_ttl(
                    actor_id, target_id, reminder_ttl
                )
                await enter_group_reminder_card(
                    callback.message, actor_id, service_id, target_id
                )
            elif action == "default":
                if pending.get("step") != "menu":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                await enter_default_template(callback.message, actor_id, service_id)
            elif action == "report":
                if pending.get("step") != "menu":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                await enter_admin_report_template(
                    callback.message, actor_id, service_id
                )
            elif action == "edit_report":
                if pending.get("step") != "admin_report":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                pending["step"] = "admin_report_text"
                await _send_dialog(
                    callback.message,
                    "Введите шаблон отчёта админам.\n\n"
                    + template_fields_help(REPORT_FIELDS),
                    reply_markup=notification_edit_controls(
                        service_id, session_id
                    ),
                    parse_mode=None,
                )
            elif action == "tpl_preview":
                await show_template_preview(
                    callback, actor_id, service_id, session_id
                )
                callback_answered = True
            elif action == "tpl_back":
                if pending.get("step") != "template_preview":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                if pending.get("template_preview_kind") == "report":
                    await enter_admin_report_template(
                        callback.message, actor_id, service_id
                    )
                else:
                    await enter_default_template(
                        callback.message, actor_id, service_id
                    )
            elif action == "reset_report":
                if pending.get("step") != "admin_report":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                pending["admin_report_template"] = None
                pending["admin_report_template_edited"] = True
                await enter_admin_report_template(
                    callback.message, actor_id, service_id
                )
            elif action == "root_back":
                if pending.get("step") not in {
                    "default_template",
                    "admin_report",
                    "reminder_menu",
                }:
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                await show_notification_settings_menu(
                    callback.message, actor_id, service_id
                )
            elif action == "list":
                if pending.get("step") not in {
                    "menu",
                    "group_reminder_preview",
                }:
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                await show_reminder_rules_menu(
                    callback.message, actor_id, service_id
                )
            elif action == "page":
                if pending.get("step") != "reminder_menu" or reminder_id is None:
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                pages = max(
                    1, (len(notification_reminders(registry, pending)) + 5) // 6
                )
                if (
                    not 0 <= reminder_id < pages
                    or abs(reminder_id - pending.get("reminder_page", 0)) != 1
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                await show_reminder_rules_menu(
                    callback.message, actor_id, service_id, page=reminder_id
                )
            elif action == "send_now":
                reminder = registry.get_group_reminder(reminder_id)
                if (
                    pending.get("step") != "group_reminder_card"
                    or pending.get("reminder_id") != reminder_id
                    or reminder is None
                    or reminder["service_id"] != service_id
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                await show_send_now_confirm(
                    callback.message, actor_id, service_id, reminder_id
                )
            elif action == "send_now_ok":
                prepared = pending.pop("send_now", None)
                service = registry.get_service(service_id)
                reminder = registry.get_group_reminder(reminder_id)
                if (
                    prepared is None
                    or prepared["reminder_id"] != reminder_id
                    or reminder is None
                    or reminder["service_id"] != service_id
                    or prepared["snapshot"] != send_now_snapshot(reminder)
                    or service is None
                    or not (service.get("group_chat_id") or service.get("max_chat_id"))
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                if not plain_text(prepared.get("text") or "").strip():
                    await _answer_callback(callback, "⚠️ Текст напоминания пуст. Откройте предпросмотр заново.")
                    return
                ttl_hours = reminder.get("ttl_hours")
                if ttl_hours is None:
                    ttl_hours = service.get("group_reminder_ttl_hours")
                if service.get("group_chat_id") and ttl_hours is not None and not prepared.get("event_date"):
                    await _answer_callback(
                        callback,
                        "⚠️ Не удалось определить дату для срока жизни сообщения.",
                    )
                    return
                max_status = ""
                message_refs: list[tuple[int, int]] = []
                try:
                    check_state = getattr(context, "group_preview_state", None)
                    route = reminder_edits.delivery_route(registry, service) if service.get("group_chat_id") else None
                    if check_state is not None and (
                        prepared.get("event_date") is None
                        or check_state(
                            service_id, prepared["event_date"],
                            prepared.get("source_sunday"),
                        )
                        != prepared.get("schedule_state")
                        or (
                            prepared.get("assignment_weeks") is not None
                            and prepared.get("task") and not prepared.get("source_sunday")
                            and context.reminder_task_weeks(reminder, prepared["event_date"])
                            != prepared["assignment_weeks"]
                        )
                    ):
                        await _answer_callback(
                            callback, "⚠️ График изменился. Откройте предпросмотр заново."
                        )
                        return
                    if prepared.get("assignment_state"):
                        field_state = getattr(context, "assignment_fields_state", None)
                        if field_state is None or field_state(
                            service_id, prepared["event_date"],
                            prepared["template"], prepared["task"],
                            prepared.get("assignment_source_sunday", prepared.get("source_sunday")),
                        ) != prepared["assignment_state"]:
                            await _answer_callback(
                                callback,
                                "⚠️ Связанные назначения или дата изменились. "
                                "Откройте предпросмотр заново.",
                            )
                            return
                    if service.get("max_chat_id"):
                        max_queued = False
                        try:
                            max_queued = registry.queue_manual_max_reminder(
                                service_id, service["max_chat_id"], prepared["request_id"], prepared["text"],
                                reminder_id=reminder_id, event_date=prepared.get("event_date"), ttl_hours=ttl_hours,
                            )
                        except Exception:
                            debug.exception("Не удалось поставить ручное напоминание MAX в очередь")
                        max_status = "MAX: в очереди." if max_queued else "⚠️ MAX: не добавлено в очередь."
                    if service.get("group_chat_id"):
                        started = datetime.now(timezone.utc)
                        tracked_send = reminder_journal.telegram_sender(
                            registry, context.bot.send_message, service_id, reminder_id,
                            prepared.get("event_date"), "manual", ttl_hours, debug,
                            request_id=prepared.get("request_id"),
                        )
                        await send_to_service_group(
                            lambda chat_id, text, **kwargs: send_telegram_screen(
                                tracked_send, chat_id, text,
                                limit=TELEGRAM_TEXT_LIMIT,
                                on_message=(
                                    lambda message: reminder_edits.capture(
                                        message_refs, route, message, chat_id, kwargs.get("message_thread_id"),
                                    )
                                ),
                                **kwargs,
                            ),
                            service["group_chat_id"], prepared["text"], service,
                            registry=registry, logger=debug,
                        )
                        reminder_edits.remember(
                            registry, route, reminder, message_refs, prepared["event_date"],
                            prepared.get("source_sunday"), started.astimezone(context.timezone).date(),
                            ttl_hours, started, debug, prepared.get("assignment_state"),
                            assignment_weeks=prepared.get("assignment_weeks"),
                            delivered_at=getattr(tracked_send, "accepted_at", None),
                        )
                except Exception:  # noqa: BLE001
                    if ttl_hours is not None and message_refs:
                        try:
                            try:
                                registry.capture_group_reminder_messages(
                                    service_id, reminder_id,
                                    prepared["event_date"],
                                    tuple(message_refs), ttl_hours,
                                )
                            except Exception:
                                debug.exception(
                                    "Не удалось сохранить снимок сообщений "
                                    "напоминания сейчас"
                                )
                            registry.record_group_reminder_messages(
                                service_id, reminder_id,
                                prepared["event_date"],
                                tuple(message_refs), ttl_hours,
                            )
                        except Exception:
                            debug.exception(
                                "Не удалось запланировать удаление частично "
                                "отправленного напоминания сейчас"
                            )
                    debug.exception("Не удалось отправить напоминание сейчас")
                    await _answer_callback(
                        callback, f"⚠️ Telegram: ошибка. {max_status}" if max_status
                        else "❌ Не удалось отправить в чат служения."
                    )
                    return
                if service.get("group_chat_id") and ttl_hours is not None:
                    try:
                        try:
                            registry.capture_group_reminder_messages(
                                service_id, reminder_id,
                                prepared["event_date"],
                                tuple(message_refs), ttl_hours,
                            )
                        except Exception:
                            debug.exception(
                                "Не удалось сохранить снимок сообщений "
                                "напоминания сейчас"
                            )
                        registry.record_group_reminder_messages(
                            service_id, reminder_id,
                            prepared["event_date"],
                            tuple(message_refs), ttl_hours,
                        )
                    except Exception:
                        debug.exception(
                            "Не удалось запланировать удаление группового "
                            "напоминания, отправленного сейчас"
                        )
                        await _notify_admin(
                            context.bot,
                            context.admin_id,
                            "Напоминание отправлено вручную, но срок его "
                            "удаления не удалось сохранить. Проверьте журнал "
                            "и при необходимости удалите сообщение вручную.",
                            debug,
                        )
                        await _answer_callback(
                            callback,
                            f"⚠️ Отправлено, но автоудаление не запланировано. {max_status}".rstrip(),
                        )
                        return
                interaction.info(
                    "Ручная отправка напоминания: service=%s reminder=%s actor=%s telegram=%s %s",
                    service_id, reminder_id, actor_id, bool(service.get("group_chat_id")), max_status,
                )
                await enter_group_reminder_card(
                    callback.message, actor_id, service_id, reminder_id
                )
                result_text = "✅ Отправлено в чат служения"
                if max_status:
                    result_text = ("Telegram: отправлено. " if service.get("group_chat_id") else "") + max_status
                await _answer_callback(callback, result_text)
                callback_answered = True
            elif action == "preview":
                preview_session_id = session_id
                reminder = registry.get_group_reminder(reminder_id)
                if reminder is None or reminder["service_id"] != service_id:
                    raise ValueError(
                        "Групповое напоминание больше не существует."
                    )
                service = registry.get_service(service_id)
                if service is None:
                    raise ValueError("Служение не найдено.")
                occurrence = upcoming_group_reminder(
                    registry, reminder, datetime.now(context.timezone)
                )
                if occurrence is None:
                    raise ValueError("Период напоминания завершён.")
                event_date, send_date, source_sunday, period_label = occurrence
                preview_dates = {
                    "date": period_label or event_date.strftime("%d.%m.%Y"),
                    "send_date": send_date.strftime("%d.%m.%Y"),
                    "time": reminder["reminder_time"],
                    "period": period_label,
                    "event_date": (
                        source_sunday.isoformat()
                        if source_sunday is not None else event_date.isoformat()
                    ),
                    "source_sunday": (
                        source_sunday.isoformat()
                        if source_sunday is not None else None
                    ),
                }
                preview_request_id = secrets.token_urlsafe(12)
                pending["preview_request_id"] = preview_request_id

                def preview_is_current(*, require_preview_step: bool) -> bool:
                    active = pending_inputs.get(actor_id)
                    return (
                        active is pending
                        and active.get("session_id") == preview_session_id
                        and active.get("reminder_id") == reminder_id
                        and active.get("preview_request_id")
                        == preview_request_id
                        and active.get("step")
                        == (
                            "group_reminder_preview"
                            if require_preview_step
                            else "group_reminder_card"
                        )
                    )

                await _answer_callback(callback)
                callback_answered = True
                if not preview_is_current(require_preview_step=False):
                    return
                pending["step"] = "group_reminder_preview"
                await _send_dialog(
                    callback.message,
                    "⏳ Загружаю данные графика для предпросмотра...",
                    parse_mode=None,
                )

                if not preview_is_current(require_preview_step=True):
                    return

                preview_loader = getattr(
                    context, "get_group_reminder_preview", None
                )
                if not callable(preview_loader):
                    debug.error(
                        "Функция предпросмотра группового напоминания "
                        "не настроена"
                    )
                    result = {
                        **preview_dates,
                        "text": "",
                        "has_data": False,
                        "error": "Не удалось загрузить график. Попробуйте позже.",
                    }
                else:
                    try:
                        result = await preview_loader(reminder_id)
                    except sqlite3.Error:
                        debug.exception(
                            "Не удалось прочитать настройки напоминания "
                            "для предпросмотра"
                        )
                        result = {
                            **preview_dates,
                            "text": "",
                            "has_data": False,
                            "error": (
                                "Не удалось прочитать настройки напоминания."
                            ),
                        }
                    except ValueError as exc:
                        debug.exception(
                            "Предпросмотр группового напоминания "
                            "стал недоступен во время загрузки"
                        )
                        result = {
                            **preview_dates,
                            "text": "",
                            "has_data": False,
                            "error": str(exc),
                        }
                    except Exception:
                        debug.exception(
                            "Не удалось загрузить график для предпросмотра"
                        )
                        result = {
                            **preview_dates,
                            "text": "",
                            "has_data": False,
                            "error": (
                                "Не удалось загрузить график. Попробуйте позже."
                            ),
                        }

                if not preview_is_current(require_preview_step=True):
                    return

                preview_date = result.get("date", "")
                header = (
                    f"👁 Предпросмотр · {service_label(service)}\n\n"
                    + (
                        f"📆 Период: {preview_date}\n"
                        if result.get("period") else
                        f"📅 Собрание: {preview_date}\n"
                    )
                    + f"✉️ Отправка: {result.get('send_date', '—')} "
                    f"в {result['time']}\n\n"
                    "──────────────────\n\n"
                )
                if result.get("error") == (
                    "Не удалось прочитать настройки напоминания."
                ):
                    text = f"❌ {result['error']}"
                elif result.get("error"):
                    text = header
                    if result["error"].startswith(
                        "Нет данных из графика"
                    ):
                        text += (
                            f"⚠️ {result['error']}\n"
                            "Предпросмотр временно недоступен."
                        )
                    elif result["error"].startswith(
                        "Не удалось загрузить график"
                    ):
                        text += f"⚠️ {result['error']}"
                    else:
                        text += f"❌ {result['error']}"
                elif result.get("has_data"):
                    preview_text = (
                        result.get("text") or "⚪ Текст напоминания пуст."
                    )
                    preview_chunks = _telegram_text_chunks(
                        preview_text, limit=3800
                    )
                    if len(preview_chunks) > 1:
                        preview_text = (
                            preview_chunks[0] + "\n... (текст обрезан)"
                        )
                    text = header + preview_text
                    text += "".join(
                        f"\n\n⚠️ {warning}" for warning in result.get("warnings", [])
                    )
                else:
                    text = header + "⚠️ Предпросмотр временно недоступен."
                back_button = InlineKeyboardMarkup(
                    inline_keyboard=[[
                        InlineKeyboardButton(
                            text=(
                                "⬅️ К напоминаниям"
                                if result.get("error")
                                else "⬅️ К напоминанию"
                            ),
                            callback_data=(
                                (
                                    f"group_reminder:list:{service_id}:"
                                    f"{preview_session_id}"
                                )
                                if result.get("error")
                                else (
                                    f"group_reminder:back:{service_id}:"
                                    f"{preview_session_id}"
                                )
                            ),
                        )
                    ]]
                )
                await _send_dialog(
                    callback.message,
                    text,
                    reply_markup=back_button,
                    _dialog_text_limit=4096,
                    parse_mode=None,
                )
            elif action == "edit_default":
                if pending.get("step") != "default_template":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                pending["step"] = "group_default_text"
                await _send_dialog(
                    callback.message,
                    "Введите шаблон по умолчанию.\n\n"
                    + template_fields_help(GROUP_FIELDS),
                    reply_markup=notification_edit_controls(
                        service_id, session_id
                    ),
                    parse_mode=None,
                )
            elif action == "reset_default":
                if pending.get("step") != "default_template":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                pending["group_template"] = None
                await enter_default_template(
                    callback.message, actor_id, service_id
                )
            elif action == "add":
                if pending.get("step") != "reminder_menu":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                pending["group_reminder_draft"] = {
                    "task": pending.get("notify_task") if pending.get("notify_scoped") else None,
                    "issue_id": pending.get("notify_issue_id") if pending.get("notify_scoped") else None,
                }
                await ask_new_group_reminder_step(
                    callback.message, pending, "group_reminder_new_days"
                )
            elif action == "new_default":
                if (
                    pending.get("step") != "group_reminder_new_text"
                    or pending.get("group_reminder_draft") is None
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                pending["group_reminder_draft"]["body"] = None
                await finish_new_group_reminder(
                    callback.message, actor_id, service_id
                )
            elif action in {"mrg_ok", "mrg_sep", "mrg_no"}:
                merge = pending.get("group_reminder_merge")
                if (
                    pending.get("step") != "group_reminder_merge"
                    or merge is None
                    or merge["request_id"] != merge_token
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                source_id = merge["source_id"]
                if action == "mrg_ok":
                    merge_changes = (
                        {"body": merge["merged_body"]}
                        if merge["merged_body"] is not None
                        else {}
                    )
                    try:
                        registry.merge_group_reminder(
                            actor_id,
                            merge["target_id"],
                            expected_slot=merge["target_slot"],
                            expected_ttl=merge["target_ttl"],
                            expected_task=merge["task"], expected_issue_id=merge["issue_id"],
                            source_id=source_id,
                            source_slot=merge["source_slot"],
                            **merge_changes,
                        )
                    except ValueError:
                        target = registry.get_group_reminder(merge["target_id"])
                        current_service = registry.get_service(service_id)
                        current_ttl = (
                            target.get("ttl_hours")
                            if target and target.get("ttl_hours") is not None
                            else current_service.get("group_reminder_ttl_hours")
                            if current_service else None
                        )
                        if (
                            target and current_service
                            and target["service_id"] == service_id
                            and target["task"] == merge["task"]
                            and target["enabled"]
                            and (target["reminder_days"], target["reminder_time"])
                            == merge["target_slot"]
                            and current_ttl != merge["target_ttl"]
                        ):
                            source = (
                                registry.get_group_reminder(source_id)
                                if source_id is not None else None
                            )
                            if source_id is not None and (
                                not source or source["service_id"] != service_id
                                or (source["reminder_days"], source["reminder_time"])
                                != merge["source_slot"]
                            ):
                                raise
                            await _answer_callback(
                                callback, "⚠️ Срок жизни изменился. Подтвердите заново."
                            )
                            await offer_group_reminder_merge(
                                callback.message, actor_id, service_id, target,
                                days=merge["days"], time=merge["time"],
                                body=merge["body"], source_id=source_id,
                                source_slot=merge["source_slot"], period=source,
                            )
                            return
                        raise
                    pending.pop("group_reminder_merge", None)
                    pending.pop("group_reminder_draft", None)
                    if source_id is not None or merge["merged_body"] is not None:
                        await refresh_jobs()
                    await enter_group_reminder_card(
                        callback.message, actor_id, service_id,
                        merge["target_id"],
                    )
                elif action == "mrg_sep":
                    if source_id is None:
                        opened_id = registry.add_group_reminder(
                            actor_id,
                            service_id,
                            merge["days"],
                            merge["time"],
                            merge["body"],
                            task=merge["task"], issue_id=merge["issue_id"],
                            allow_duplicate=True,
                        )
                    else:
                        registry.update_group_reminder(
                            actor_id,
                            source_id,
                            days=merge["days"],
                            time=merge["time"],
                            allow_duplicate=True,
                        )
                        opened_id = source_id
                    pending.pop("group_reminder_merge", None)
                    pending.pop("group_reminder_draft", None)
                    await refresh_jobs()
                    await enter_group_reminder_card(
                        callback.message, actor_id, service_id, opened_id
                    )
                elif source_id is None:
                    pending.pop("group_reminder_merge", None)
                    pending.pop("group_reminder_draft", None)
                    await show_reminder_rules_menu(
                        callback.message, actor_id, service_id
                    )
                else:
                    pending.pop("group_reminder_merge", None)
                    pending.pop("group_reminder_draft", None)
                    await enter_group_reminder_card(
                        callback.message, actor_id, service_id, source_id
                    )
            elif action == "back":
                if pending.get("step") not in {
                    "group_reminder_card",
                    "group_reminder_delete",
                    "group_reminder_preview",
                    "group_reminder_task",
                    "group_reminder_period",
                    "group_reminder_period_input",
                }:
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                if pending["step"] in {
                    "group_reminder_delete",
                    "group_reminder_preview",
                    "group_reminder_task",
                    "group_reminder_period",
                    "group_reminder_period_input",
                }:
                    await enter_group_reminder_card(
                        callback.message,
                        actor_id,
                        service_id,
                        pending["reminder_id"],
                    )
                else:
                    await show_reminder_rules_menu(
                        callback.message, actor_id, service_id
                    )
            elif action == "period_menu":
                if (
                    pending.get("step") != "group_reminder_card"
                    or reminder_id != pending.get("reminder_id")
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                await show_group_reminder_period(
                    callback.message, actor_id, service_id, reminder_id
                )
            elif action in {"period_from", "period_until"}:
                # reminder_id здесь — напоминание × PERIOD_CHOICE_BASE + номер
                # воскресенья (0 — без границы).
                target_id, index = divmod(reminder_id, PERIOD_CHOICE_BASE)
                choices = pending.get("period_choices", [])
                if (
                    pending.get("step") != "group_reminder_period"
                    or target_id != pending.get("reminder_id")
                    or pending.get("period_pick_until") != (action == "period_until")
                    or not 0 <= index <= len(choices)
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                picked = choices[index - 1] if index else None
                if action == "period_from":
                    await show_group_reminder_period(
                        callback.message, actor_id, service_id,
                        pending["reminder_id"], picked, pick_until=True,
                    )
                else:
                    reminder = registry.get_group_reminder(
                        pending["reminder_id"],
                    )
                    if reminder is None:
                        raise ValueError(
                            "Групповое напоминание больше не существует."
                        )
                    offsets = reminder_period_offsets(
                        registry, reminder, pending.get("period_from"), picked,
                    )
                    registry.set_group_reminder_period(
                        actor_id, pending["reminder_id"],
                        pending.get("period_from"), picked,
                        today=datetime.now(context.timezone).date(),
                        period_end_offset=offsets[1],
                    )
                    await refresh_jobs()
                    await enter_group_reminder_card(
                        callback.message, actor_id, service_id,
                        pending["reminder_id"],
                    )
            elif action == "period_clear":
                if (
                    pending.get("step") != "group_reminder_period"
                    or reminder_id != pending.get("reminder_id")
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                registry.set_group_reminder_period(
                    actor_id, pending["reminder_id"], None, None,
                    today=datetime.now(context.timezone).date(),
                )
                await refresh_jobs()
                await enter_group_reminder_card(
                    callback.message, actor_id, service_id, pending["reminder_id"]
                )
            elif action == "period_input":
                if (
                    pending.get("step") != "group_reminder_period"
                    or reminder_id != pending.get("reminder_id")
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                pending["step"] = "group_reminder_period_input"
                pending["group_reminder_input"] = {
                    "reminder_id": pending["reminder_id"], "field": "period",
                }
                await _send_dialog(
                    callback.message,
                    "Введите даты воскресений «с — по», например: "
                    "01.11.2026 27.12.2026. Без начала: «- 27.12.2026», "
                    "без окончания: «01.11.2026 -».",
                    reply_markup=notification_edit_controls(
                        service_id, session_id
                    ),
                    parse_mode=None,
                )
            elif action == "task_menu":
                if pending.get("step") != "group_reminder_card":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                await show_group_reminder_tasks(
                    callback.message, actor_id, service_id, reminder_id
                )
            elif action == "task_pick":
                # reminder_id здесь — номер варианта (0 — все задачи).
                choices = pending.get("task_choices", [])
                if (
                    pending.get("step") != "group_reminder_task"
                    or not 0 <= reminder_id <= len(choices)
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                task, issue_id = choices[reminder_id - 1] if reminder_id else (None, None)
                registry.set_group_reminder_task(
                    actor_id, pending["reminder_id"], task, issue_id=issue_id,
                )
                if pending.get("notify_scoped"):
                    pending["notify_task"] = task
                    pending["notify_issue_id"] = issue_id
                    pending["reminder_page"] = 0
                await enter_group_reminder_card(
                    callback.message, actor_id, service_id,
                    pending["reminder_id"],
                )
            elif action in {"open", "nav"}:
                expected_step = (
                    "reminder_menu" if action == "open" else "group_reminder_card"
                )
                allowed_ids = {
                    item["id"]
                    for item in notification_reminders(registry, pending)
                }
                if action == "open":
                    allowed_ids.intersection_update(
                        pending.get("reminder_menu_ids", [])
                    )
                if (
                    pending.get("step") != expected_step
                    or reminder_id not in allowed_ids
                ):
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                await enter_group_reminder_card(
                    callback.message, actor_id, service_id, reminder_id
                )
            elif action in {"edit_days", "edit_time", "edit_text"}:
                if pending.get("step") != "group_reminder_card":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                reminder = registry.get_group_reminder(reminder_id)
                if reminder is None or reminder["service_id"] != service_id:
                    raise ValueError("Групповое напоминание больше не существует.")
                field = action.removeprefix("edit_")
                pending["group_reminder_input"] = {
                    "reminder_id": reminder_id,
                    "field": field,
                }
                pending["step"] = f"group_reminder_{field}"
                prompts = {
                    "days": f"Введите срок до события от 0 до 6. Сейчас: "
                    f"{reminder['reminder_days']}.",
                    "time": f"Введите локальное время HH:MM. Сейчас: "
                    f"{reminder['reminder_time']}.",
                    "text": "Введите собственный текст напоминания.\n\n"
                    + template_fields_help(
                        GROUP_FIELDS + ("task", "task_responsibles")
                        if reminder.get("task")
                        else GROUP_FIELDS
                    ),
                }
                await _send_dialog(
                    callback.message,
                    prompts[field],
                    reply_markup=notification_edit_controls(
                        service_id, session_id
                    ),
                    parse_mode=None,
                )
            elif action in {"toggle", "reset_text"}:
                if pending.get("step") != "group_reminder_card":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                reminder = registry.get_group_reminder(reminder_id)
                if reminder is None or reminder["service_id"] != service_id:
                    raise ValueError("Групповое напоминание больше не существует.")
                if action == "toggle":
                    if not reminder["enabled"] and group_reminder_period_status(
                        registry, reminder, datetime.now(context.timezone).date()
                    ) == "ended":
                        raise ValueError(
                            "Период напоминания завершён — задайте новый "
                            "период в «🗓 Период»."
                        )
                    registry.update_group_reminder(
                        actor_id, reminder_id,
                        enabled=not reminder["enabled"],
                    )
                    await refresh_jobs()
                else:
                    registry.update_group_reminder(
                        actor_id, reminder_id, body=None
                    )
                await enter_group_reminder_card(
                    callback.message, actor_id, service_id, reminder_id
                )
            elif action == "delete_prompt":
                if pending.get("step") != "group_reminder_card":
                    await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
                    return
                pending["step"] = "group_reminder_delete"
                confirm = InlineKeyboardMarkup(
                    inline_keyboard=[[
                        InlineKeyboardButton(
                            text="🗑 Да, удалить",
                            callback_data=(
                                f"group_reminder:delete:{service_id}:"
                                f"{reminder_id}:{session_id}"
                            ),
                        ),
                        InlineKeyboardButton(
                            text="⬅️ Отмена",
                            callback_data=(
                                f"group_reminder:back:{service_id}:"
                                f"{reminder_id}:{session_id}"
                            ),
                        ),
                    ]]
                )
                await _send_dialog(
                    callback.message,
                    "Удалить это групповое напоминание?",
                    reply_markup=confirm,
                    parse_mode=None,
                )
            elif action == "delete":
                if pending.get("step") != "group_reminder_delete":
                    await _answer_callback(callback, "⚠️ Подтверждение устарело.")
                    return
                registry.delete_group_reminder(actor_id, reminder_id)
                await refresh_jobs()
                await show_reminder_rules_menu(
                    callback.message, actor_id, service_id
                )
            elif action == "cancel_input":
                input_info = pending.pop("group_reminder_input", None)
                if input_info is None:
                    await _answer_callback(callback, "⚠️ Действие устарело.")
                    return
                await enter_group_reminder_card(
                    callback.message, actor_id, service_id,
                    input_info["reminder_id"],
                )
            elif action == "cancel_delete":
                if pending.get("step") != "group_reminder_delete":
                    await _answer_callback(callback, "⚠️ Подтверждение устарело.")
                    return
                await enter_group_reminder_card(
                    callback.message, actor_id, service_id, reminder_id
                )
            else:
                await _answer_callback(callback, "⚠️ Неизвестное действие.")
                return
        except (PermissionError, ValueError) as exc:
            if action == "preview" and callback_answered:
                return
            await _answer_callback(callback, _status_text(str(exc), "⚠️"))
            return
        except sqlite3.Error:
            debug.exception("Ошибка управления групповым напоминанием")
            if action == "preview":
                if callback_answered:
                    return
                back_button = InlineKeyboardMarkup(
                    inline_keyboard=[[
                        InlineKeyboardButton(
                            text="⬅️ К напоминаниям",
                            callback_data=(
                                f"group_reminder:list:{service_id}:"
                                f"{pending['session_id']}"
                            ),
                        )
                    ]]
                )
                await _send_dialog(
                    callback.message,
                    "❌ Не удалось прочитать настройки напоминания.",
                    reply_markup=back_button,
                    parse_mode=None,
                )
                await _answer_callback(callback)
                callback_answered = True
                return
            await _notify_admin(
                context.bot,
                context.admin_id,
                "Не удалось сохранить групповое напоминание из-за ошибки базы.",
                debug,
            )
            await _answer_callback(callback, "❌ Ошибка базы данных.")
            return
        except (OSError, RuntimeError):
            if action == "preview" and callback_answered:
                debug.exception(
                    "Не удалось завершить предпросмотр группового напоминания"
                )
                return
            debug.exception("Не удалось обновить задания групповых напоминаний")
            await _notify_admin(
                context.bot,
                context.admin_id,
                "Не удалось обновить задания групповых напоминаний.",
                debug,
            )
            await _answer_callback(callback, "❌ Не удалось обновить расписание.")
            return
        if not callback_answered:
            await _answer_callback(callback)

    def service_result_keyboard(
        service_id: str, delivery_check: bool = False
    ) -> InlineKeyboardMarkup:
        rows = []
        if delivery_check:
            rows.append([
                InlineKeyboardButton(
                    text="🧪 Проверка доставки",
                    callback_data=f"service:test_notify:{service_id}",
                )
            ])
        rows.extend([
            [
                InlineKeyboardButton(
                    text="⚙️ К настройкам служения",
                    callback_data=f"service:service_settings:{service_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📋 К списку служений",
                    callback_data="service:back_to_services:list",
                )
            ],
        ])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def test_result_keyboard(service_id: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🧪 Ещё одна проверка",
                        callback_data=f"service:test_notify:{service_id}",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="📋 К списку служений",
                        callback_data="service:back_to_services:list",
                    )
                ],
            ]
        )

    async def notification_template_preview(
        actor_id: int, service_id: str, task: str | None = None
    ) -> str:
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        if pending is None or registry is None:
            return "Предпросмотр недоступен: настройки служения не найдены."
        service = service_by_id(registry, service_id)
        if service is None:
            return "Предпросмотр недоступен: служение не найдено."
        prepare_previews = getattr(
            context, "prepare_service_test_previews", None
        )
        if not callable(prepare_previews):
            return "Предпросмотр на предстоящее воскресенье недоступен."
        try:
            previews = await prepare_previews(
                service_id,
                group_template=pending["group_template"],
                personal_templates=pending["personal_templates"],
            )
        except (
            AttributeError,
            IndexError,
            KeyError,
            OSError,
            PermissionError,
            RuntimeError,
            sqlite3.Error,
            TypeError,
            ValueError,
        ) as exc:
            debug.exception(
                "Не удалось подготовить предпросмотр шаблона службы %s",
                service_id,
            )
            return (
                "Предпросмотр на предстоящее воскресенье недоступен "
                f"({type(exc).__name__})."
            )
        if task is None:
            current = pending["group_template"] or (
                "(не задан — используется текст по умолчанию)"
            )
            return (
                f"Текущий текст группового шаблона:\n{current}\n\n"
                f"Пример текста для ввода:\n"
                f"{previews['example_group_template']}\n\n"
                f"Так будет выглядеть сообщение на "
                f"{previews['sunday_date']:%d.%m.%Y}:\n"
                f"{previews['example_group_text']}\n\n"
                f"Результат текущего шаблона на "
                f"{previews['sunday_date']:%d.%m.%Y}:\n"
                f"{previews['group_text']}"
            )

        default_template = (
            "{name}, вы назначены на задачу «{task}» службы "
            "«{service_name}» на {sunday_date}."
        )
        current = pending["personal_templates"].get(task, default_template)
        examples = [
            item
            for item in previews["personal_messages"]
            if item["task"] == task
        ]
        example_text = "\n\n".join(
            f"{item['name']}:\n{item['text']}" for item in examples
        ) or "На предстоящее воскресенье для этой задачи нет назначенных пользователей."
        return (
            f"Текущий личный шаблон для задачи «{task}»:\n{current}\n\n"
            f"Пример на {previews['sunday_date']:%d.%m.%Y} "
            f"для текущих привязок:\n{example_text}"
        )

    async def begin_notification_edit(
        message: Message, actor_id: int, service_id: str, field: str
    ) -> None:
        pending = pending_inputs.get(actor_id)
        if (
            pending is None
            or pending.get("operation") != "service_notify"
            or pending.get("service_id") != service_id
        ):
            await _send_dialog(message, "Настройка устарела. Запустите /service_notify заново.",
                parse_mode=None,
            )
            return
        if field == "reminders":
            pending["step"] = "menu"
            await show_reminder_rules_menu(message, actor_id, service_id)
            return
        if field == "personal":
            if "schedule_assignments" not in pending:
                task_loader = getattr(
                    context, "load_service_task_assignments", None
                )
                if not callable(task_loader):
                    await _send_dialog(message, "Загрузка задач из файла расписания недоступна.",
                        parse_mode=None,
                    )
                    return
                try:
                    pending["schedule_assignments"] = await task_loader(
                        service_id
                    )
                except Exception:
                    debug.exception(
                        "Не удалось прочитать задачи для личных шаблонов"
                    )
                    await _send_dialog(message, "Не удалось прочитать файл графика. "
                        "Попробуйте выбрать этот пункт ещё раз.",
                        parse_mode=None,
                    )
                    return
                pending["schedule_tasks"] = sorted(
                    pending["schedule_assignments"]
                )
            pending["step"] = "choose_notify_task"
            await send_task_choices_page(
                message, actor_id, service_id, "service_notify"
            )
            return
        prompts = {
            "days": (
                "Введите число дней до события от 0 до 6. "
                f"Текущее значение: {pending['reminder_days']}."
            ),
            "time": (
                "Введите время в формате HH:MM. "
                f"Текущее значение: {pending['reminder_time']}."
            ),
            "group_template": (
                "Введите новый текст для группы.\n\n"
                + template_fields_help(GROUP_FIELDS)
                + "\n\nПустое значение не меняет текущий текст."
            ),
        }
        if field not in prompts:
            await _send_dialog(message, "Неизвестный параметр.", parse_mode=None)
            return
        pending["step"] = field
        text = prompts[field]
        if field == "group_template":
            registry = service_registry()
            service = service_by_id(registry, service_id) if registry else None
            current_template = service["group_template"] if service else None
            if current_template:
                try:
                    validate_notification_template(
                        current_template,
                        GENERAL_GROUP_TEMPLATE_FIELDS,
                        "Шаблон группового уведомления",
                    )
                except ValueError:
                    text += (
                        "\n\n⚠️ В сохранённом шаблоне есть неподдерживаемые "
                        "поля (например, {tg_responsible}). Они не подставляются. "
                        "Замените их на {task_assignments} или "
                        "{informational_notes}."
                    )
            text += "\n\n" + await notification_template_preview(
                actor_id, service_id
            )
        chunks = _telegram_text_chunks(text)
        for index, chunk in enumerate(chunks):
            await _send_dialog(message, chunk,
                reply_markup=(
                    notification_edit_controls(
                        service_id, pending["session_id"]
                    )
                    if index == len(chunks) - 1
                    else None
                ),
                parse_mode=None,
            )

    def service_chat_keyboard(
        service_id: str, actor_id: int | None = None
    ) -> InlineKeyboardMarkup:
        rows = [
            [
                InlineKeyboardButton(
                    text="📡 Выбрать или изменить групповой чат",
                    callback_data=f"service:service_chat_set:{service_id}",
                )
            ],
        ]
        # Проверка доставки — здесь: она про назначенный групповой чат.
        if actor_id is not None and can_check_delivery(actor_id, service_id):
            rows.append([
                InlineKeyboardButton(
                    text="🧪 Проверка доставки",
                    callback_data=f"service:test_notify:{service_id}",
                )
            ])
        rows += [
            [
                InlineKeyboardButton(
                    text="⬅️ К настройкам",
                    callback_data=f"service:service_setup:{service_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ К карточке служения",
                    callback_data=f"service:service_settings:{service_id}",
                )
            ],
        ]
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def publication_targets(service, telegram_title):
        targets = []
        if service.get("group_chat_id"):
            targets.append("Чат служения" + (f" · «{telegram_title}»" if telegram_title else ""))
        if service.get("max_chat_id"):
            targets.append(f"MAX · «{service['max_chat_title']}»")
        return "\n".join(targets) or "Чат служения не привязан."

    async def publication_fragment_notice(registry, service_id, result):
        former = result.get("former_fragments")
        if former:
            try:
                result["former_fragment_cleanup_failed"] = not await schedule_plan.cleanup_former_fragments(
                    context.bot, registry, service_id, former, debug,
                )
            except Exception:  # noqa: BLE001
                debug.exception("Не удалось завершить очистку фрагментов в прежнем чате")
                result["former_fragment_cleanup_failed"] = True
        if result.get("fragment_cleanup_failed") or result.get("former_fragment_cleanup_failed"):
            return "\n⚠️ Не удалось убрать части неутверждённого графика. Сообщите суперадмину."
        return ""

    def publication_delivery_notice(result):
        if result.get("telegram_sent", True):
            notice = ("✅ График обновлён в чате служения" if result["publication_edited"]
                      else "✅ График отправлен в чат служения")
        elif result.get("telegram_failed") or result.get("max_failed"):
            notice = "📋 График готов к отправке."
        elif result.get("max_unchanged"):
            notice = "ℹ️ Эта версия графика уже опубликована."
        else:
            notice = "✅ График отправлен в MAX."
        if result.get("telegram_failed"):
            notice += "\n⚠️ Telegram: график не доставлен."
            if result.get("max_sent"):
                notice += "\n✅ MAX: график опубликован."
            elif result.get("max_unchanged") and not result.get("max_failed"):
                notice += "\nℹ️ MAX: эта версия графика уже опубликована."
        if result.get("max_failed"):
            notice += "\n⚠️ MAX: график не доставлен."
        return notice

    async def show_group_chat_settings(message, actor_id, service, notice=""):
        registry = service_registry()
        service_id = service["id"]
        telegram_id = service.get("group_chat_id")
        telegram_title = await group_chat_title(telegram_id)
        if not is_service_admin(actor_id, service_id):
            raise PermissionError("Недостаточно прав.")
        service = registry.get_service(service_id)
        max_title = service.get("max_chat_title")
        telegram_status = (
            f"«{telegram_title}»" if telegram_title else
            "чат назначен" if telegram_id is not None else "чат ещё не назначен"
        )
        max_status = f"«{max_title}»" if max_title else "чат ещё не назначен"
        rows = [[
            InlineKeyboardButton(text="Telegram", callback_data=f"service:service_tg:{service_id}"),
            InlineKeyboardButton(text="MAX", callback_data=f"service:service_max:{service_id}"),
        ], [
            InlineKeyboardButton(text="⬅️ К настройкам", callback_data=f"service:service_setup:{service_id}"),
            InlineKeyboardButton(text="? справка", callback_data=f"service:service_chat_help:{service_id}"),
        ]]
        if not service["enabled"] and (telegram_id is not None or service.get("max_chat_id") is not None):
            rows.insert(1, [InlineKeyboardButton(
                text="Включить служение", callback_data=f"service:service_enable:{service_id}",
            )])
        pending = registry.pending_max_link(actor_id, service_id)
        if pending:
            notice += f"\nНовый чат MAX · «{pending['candidate_title']}». Подтвердите замену."
            rows.insert(1, [InlineKeyboardButton(
                text="✅ Подтвердить замену",
                callback_data=f"service:maxok_{pending['digest'][:12]}:{service_id}",
            )])
        await _send_dialog(
            message,
            f"📡 {service_label(service)} › Групповой чат\n\n"
            f"Telegram · {telegram_status}\nMAX · {max_status}"
            + (f"\n\n{notice.strip()}" if notice else ""),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode=None,
            _dialog_keep_rows=True, _dialog_add_button_icons=False,
        )

    async def begin_notify_template(
        message: Message, actor_id: int, service_id: str, task: str
    ) -> None:
        pending = pending_inputs.get(actor_id)
        if pending is None or pending.get("operation") != "service_notify":
            await _send_dialog(message, "Запрос настройки устарел. Запустите /service_notify заново.",
                parse_mode=None,
            )
            return
        pending["active_task"] = task
        pending["step"] = "notify_template"
        is_informational = task_is_informational(
            pending.get("schedule_assignments", {}).get(task, [])
        )
        display_task = (
            f"ℹ️ {task} · инфо" if is_informational else task
        )
        text = (
            f"Введите индивидуальный текст напоминания для задачи "
            f"«{display_task}». Шаблоны: {{name}}, {{task}}, {{service_name}}, "
            f"{{sunday_date}}, {{telegram_id}}, {{username}}, {{event_notes}}.\n\n"
            + await notification_template_preview(
                actor_id, service_id, task
            )
        )
        chunks = _telegram_text_chunks(text)
        for index, chunk in enumerate(chunks):
            await _send_dialog(message, chunk,
                reply_markup=(
                    notification_edit_controls(
                        service_id, pending["session_id"]
                    )
                    if index == len(chunks) - 1
                    else None
                ),
                parse_mode=None,
            )

    async def save_notification_setup(
        message: Message, actor_id: int
    ) -> None:
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        if (
            pending is None
            or pending.get("operation") != "service_notify"
            or registry is None
        ):
            await _send_dialog(message, "Пошаговая настройка уведомлений устарела.",
                parse_mode=None,
            )
            return
        service = service_by_id(registry, pending["service_id"])
        if service is None:
            await _send_dialog(message, "Служение больше не существует.", parse_mode=None)
            return
        try:
            registry.set_service_default_template(
                actor_id,
                pending["service_id"],
                pending["group_template"],
            )
            registry.set_service_personal_templates(
                actor_id,
                pending["service_id"],
                pending["personal_templates"],
            )
            # Только если шаблон меняли в этой настройке: иначе снимок
            # сессии затёр бы правку другого админа.
            if pending.get("admin_report_template_edited"):
                registry.set_admin_report_template(
                    actor_id, pending["service_id"],
                    pending.get("admin_report_template"),
                )
            refresh_reminders = getattr(
                context, "refresh_service_reminder_jobs", None
            )
            if callable(refresh_reminders):
                await refresh_reminders()
        except (PermissionError, ValueError) as exc:
            await _send_dialog(message, _status_text(str(exc), "❌"), parse_mode=None)
            return
        except sqlite3.Error:
            debug.exception("Не удалось сохранить настройки уведомлений")
            await _send_dialog(message, "Не удалось сохранить настройки уведомлений из-за ошибки базы.",
                parse_mode=None,
            )
            return
        except (OSError, RuntimeError):
            debug.exception("Не удалось обновить задания уведомлений")
            await _send_dialog(
                message,
                "Не удалось обновить расписание уведомлений. Попробуйте позже.",
                parse_mode=None,
            )
            return
        pending_inputs.pop(actor_id, None)
        await clean_previous_menu_by_id(
            context.bot,
            pending.get("menu_chat_id"),
            pending.get("menu_message_id"),
            debug,
        )
        await _send_dialog(
            message,
            f"✅ Настройки уведомлений служения "
            f"«{service_label(service)}» "
            "сохранены.",
            reply_markup=service_result_keyboard(pending["service_id"]),
            parse_mode=None,
        )

    @admin_router.callback_query(F.data.startswith("task:"))
    async def on_task_choice(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback,)
            return
        parts = callback.data.split(":")
        if len(parts) != 3:
            await _answer_callback(callback,"❌ Некорректный выбор задачи.")
            return
        _, operation, token = parts
        selection = pending_task_choices.pop(token, None)
        if (
            selection is None
            or selection[0] != callback.from_user.id
            or selection[1] != operation
        ):
            await _answer_callback(callback,"⚠️ Выбор устарел. Начните команду заново.")
            return
        _, _, service_id, task = selection
        pending = pending_inputs.get(callback.from_user.id)
        if (
            pending is None
            or pending.get("operation") != "service_contact"
            or pending.get("service_id") != service_id
            or pending.get("step") != "choose_task"
            or task is None
            or task not in pending.get("schedule_tasks", [])
        ):
            await _answer_callback(callback,"⚠️ Запрос задачи устарел.")
            return
        await offer_contact_name_choices(
            callback.message, callback.from_user.id, service_id, task
        )
        await _answer_callback(callback,)

    @admin_router.callback_query(F.data.startswith("notify_task:"))
    async def on_notify_task_choice(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback,)
            return
        token = callback.data.partition(":")[2]
        selection = pending_notify_task_choices.pop(token, None)
        pending = pending_inputs.get(callback.from_user.id)
        if (
            selection is None
            or selection[0] != callback.from_user.id
            or pending is None
            or pending.get("operation") != "service_notify"
            or pending.get("service_id") != selection[1]
            or pending.get("step") != "choose_notify_task"
            or (
                selection[2] is not None
                and selection[2] not in pending.get("schedule_tasks", [])
            )
        ):
            await _answer_callback(callback,"⚠️ Выбор устарел. Начните настройку заново.")
            return
        task = selection[2]
        if task is None:
            await show_notification_settings_menu(
                callback.message, callback.from_user.id, selection[1]
            )
        else:
            await begin_notify_template(
                callback.message, callback.from_user.id, selection[1], task
            )
        await _answer_callback(callback,)

    @admin_router.callback_query(F.data.startswith("notify_task_new:"))
    async def on_notify_new_task(callback: CallbackQuery) -> None:
        await _answer_callback(callback,
            "Добавление произвольных задач отключено. "
            "Используйте задачи из файла расписания."
        )

    async def offer_user_selection(
        message: Message, actor_id: int, service_id: str
    ) -> None:
        pending = pending_inputs.setdefault(actor_id, {})
        pending.update(
            {
                "operation": "service_admin_add",
                "service_id": service_id,
                "step": "await_user",
            }
        )
        request_id = new_share_request_id()
        pending_shares[request_id] = (
            actor_id, "service_admin_add", service_id, None, None
        )
        keyboard = ReplyKeyboardMarkup(
            keyboard=[
                [
                    KeyboardButton(
                        text="Выбрать пользователя",
                        request_users=KeyboardButtonRequestUsers(
                            request_id=request_id,
                            user_is_bot=False,
                            max_quantity=1,
                            request_name=True,
                            request_username=True,
                        ),
                    )
                ]
            ],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        await _send_dialog(message, "Нажмите кнопку и выберите пользователя в Telegram. "
            "Либо отправьте его Telegram ID, при желании дополнив "
            "username через пробел: 123456789 @username. "
            "Администратор также может назначить самого себя. "
            "Назначение подтвердите на следующем шаге.",
            reply_markup=keyboard,
            parse_mode=None,
        )

    async def offer_contact_user_selection(
        message: Message,
        actor_id: int,
        service_id: str,
        task: str,
        contact_name: str,
    ) -> None:
        pending = pending_inputs.get(actor_id)
        if (
            pending is None
            or pending.get("operation") != "service_contact"
            or pending.get("service_id") != service_id
            or pending.get("active_task") != task
        ):
            await _send_dialog(message, "Сценарий привязки устарел. Запустите /service_contact заново.",
                parse_mode=None,
            )
            return
        pending["step"] = "await_user"
        owners = pending.get("member_owners")
        expected = owners.get(contact_name) if owners is not None and not task else ...
        pending["contact_owner"] = service_registry().member_card_owner(service_id, contact_name, expected)
        pending["active_contact_name"] = contact_name
        for request_id, share in list(pending_shares.items()):
            if share[0] == actor_id and share[1] == "service_contact":
                pending_shares.pop(request_id, None)
        request_id = new_share_request_id()
        pending_shares[request_id] = (
            actor_id, "service_contact", service_id, task, contact_name
        )
        keyboard = ReplyKeyboardMarkup(
            keyboard=[
                [
                    KeyboardButton(
                        text="Выбрать ответственного",
                        request_users=KeyboardButtonRequestUsers(
                            request_id=request_id,
                            user_is_bot=False,
                            max_quantity=1,
                            request_name=True,
                            request_username=True,
                        ),
                    )
                ],
                [KeyboardButton(text=CONTACT_BACK_TEXT)],
            ],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        scope = (
            f"(задача «{task}»)" if task else "(все его задачи служения)"
        )
        await _send_dialog(message, f"Нажмите кнопку и выберите пользователя Telegram для имени "
            f"«{contact_name}» {scope}. "
            "Или отправьте Telegram ID, при желании дополнив username "
            "через пробел: 123456789 @username, — или только @username: "
            "привязка завершится, когда человек напишет боту. "
            f"«{CONTACT_BACK_TEXT}» — вернуться к выбору человека. "
            "Проверьте выбор — назначение подтвердите на следующем шаге.",
            reply_markup=keyboard,
            parse_mode=None,
        )

    def parse_manual_user(
        text: str, username_only: bool = False,
    ) -> tuple[int | None, str]:
        """«ID [@username]»; username_only — можно и один «@username»
        (ID тогда None: привязка завершится, когда человек напишет боту)."""
        parts = text.split()
        if len(parts) not in {1, 2}:
            raise ValueError(
                "Введите Telegram ID и при необходимости username "
                "через пробел, например: 123456789 @username."
            )
        if username_only and len(parts) == 1 and parts[0].startswith("@"):
            username = parts[0][1:]
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", username):
                raise ValueError("Некорректный Telegram username.")
            return None, username
        try:
            user_id = int(parts[0])
        except ValueError as exc:
            raise ValueError(
                "Telegram ID должен быть положительным числом."
            ) from exc
        if user_id <= 0:
            raise ValueError("Telegram ID должен быть положительным числом.")
        username = ""
        if len(parts) == 2:
            username = parts[1]
            if username.startswith("@"):
                username = username[1:]
        if username and not re.fullmatch(
            r"[A-Za-z][A-Za-z0-9_]{4,31}", username
        ):
            raise ValueError("Некорректный Telegram username.")
        return user_id, username

    async def ask_user_assignment_confirmation(
        message: Message,
        actor_id: int,
        service_id: str,
        operation: str,
        user_id: int,
        username: str,
        task: str | None = None,
        contact_name: str | None = None,
        display_name: str | None = None,
    ) -> None:
        if operation == "service_admin_add":
            pending = pending_inputs.setdefault(actor_id, {})
            pending.update(
                {
                    "operation": operation,
                    "service_id": service_id,
                    "step": "confirm",
                }
            )
        key = (actor_id, service_id, user_id)
        confirmation_id = secrets.token_urlsafe(8)
        pending_admin_confirmations[key] = (
            operation,
            task,
            contact_name,
            display_name,
            username,
            confirmation_id,
            pending_inputs.get(actor_id, {}).get("contact_owner", ...),
        )
        callback_prefix = (
            "service_admin" if operation == "service_admin_add"
            else "service_contact"
        )
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✅ Подтвердить",
                        callback_data=(
                            f"{callback_prefix}_confirm:{service_id}:"
                            f"{user_id}:{confirmation_id}"
                        ),
                    ),
                    InlineKeyboardButton(
                        text="✖️ Отмена",
                        callback_data=(
                            f"{callback_prefix}_cancel:{service_id}:"
                            f"{user_id}:{confirmation_id}"
                        ),
                    ),
                ]
            ]
        )
        title = (
            "назначить администратором служения"
            if operation == "service_admin_add"
            else (
                f"привязать к записи «{contact_name}» из файла "
                f"для задачи «{task}» и других задач этого имени"
            )
            if task
            else f"привязать «{contact_name}» во всех задачах служения"
        )
        user_display = display_name or f"Пользователь {user_id}"
        await _send_dialog(message, f"ℹ️ Подтвердите: {title}\n"
            f"👤 Пользователь · {user_display}"
            + (f" · @{username}" if username else "")
            + (
                f"\n🆔 Telegram ID · {ui_code(user_id)}"
                if display_name is None
                else ""
            ),
            reply_markup=keyboard,
            parse_mode=None,
        )

    def contact_member_tasks(actor_id: int, contact_name: str) -> list[str]:
        """Задачи имени в графике (для привязки во всех задачах человека)."""
        return sorted(
            schedule_task
            for schedule_task, task_info in (
                pending_inputs.get(actor_id) or {}
            ).get("schedule_assignments", {}).items()
            if not task_is_informational(task_info)
            and contact_name in task_assignment_names(task_info)
        )

    async def ask_username_binding_confirmation(
        message: Message, actor_id: int, service_id: str, username: str,
        task: str | None, contact_name: str,
    ) -> None:
        """Привязка только по @username: ID бот узнает, когда человек
        напишет ему, — до этого привязка ждёт."""
        token = secrets.token_urlsafe(6)
        pending_inputs.setdefault(actor_id, {})["username_binding"] = {
            "token": token, "service_id": service_id, "username": username,
            "task": task or "", "name": contact_name,
        }
        scope = f"задача «{task}»" if task else "все его задачи служения"
        await _send_dialog(
            message,
            f"ℹ️ Подтвердите: привязать «{contact_name}» ({scope}) к "
            f"@{username}\n\n"
            "⏳ Бот ещё не видел этого пользователя, поэтому Telegram ID "
            "пока неизвестен. Привязка завершится, когда он(а) напишет "
            "боту, нажмёт кнопку или ответит на опрос, — вам придёт "
            "сообщение. Попросите человека написать боту /start.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="✅ Подтвердить",
                    callback_data=f"ubind:ok:{service_id}:{token}",
                ),
                InlineKeyboardButton(
                    text="✖️ Отмена",
                    callback_data=f"ubind:no:{service_id}:{token}",
                ),
            ]]),
            parse_mode=None,
        )

    @admin_router.callback_query(F.data.startswith("ubind:"))
    async def on_username_binding(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback)
            return
        actor_id = callback.from_user.id
        parts = callback.data.split(":")
        pending = pending_inputs.get(actor_id) or {}
        binding = pending.get("username_binding")
        if (
            len(parts) != 4 or binding is None
            or binding["service_id"] != parts[2]
            or binding["token"] != parts[3]
        ):
            await _answer_callback(
                callback, "⚠️ Запрос устарел. Начните привязку заново."
            )
            return
        pending.pop("username_binding", None)
        service_id, task, name = (
            binding["service_id"], binding["task"], binding["name"]
        )
        notice = "✅ Назначение отменено."
        if parts[1] == "ok":
            registry = service_registry()
            try:
                if registry is None:
                    raise ValueError("Реестр настроек служений недоступен.")
                registry.add_username_binding(
                    actor_id, service_id, name, task, binding["username"],
                    () if task else contact_member_tasks(actor_id, name),
                    expected_membership=pending.get("contact_owner", ...),
                )
            except (PermissionError, ValueError) as exc:
                notice = _status_text(str(exc), "❌")
            except sqlite3.Error:
                debug.exception("Не удалось сохранить привязку по username")
                notice = "❌ Не удалось сохранить привязку из-за ошибки базы данных."
            else:
                username_waiting["names"] = None
                notice = (
                    f"⏳ «{name}» привяжется к @{binding['username']}, когда "
                    "он(а) напишет боту — вам придёт сообщение."
                )
        if task:
            contact_pending = pending_inputs.get(actor_id)
            if contact_pending is not None:
                contact_pending["step"] = "choose_contact_person"
                contact_pending.pop("active_contact_name", None)
            await offer_contact_name_choices(
                callback.message, actor_id, service_id, task, notice=notice,
            )
        else:
            await send_member_choices(
                callback.message, actor_id, service_id,
                pending.get("member_page", 0), notice=notice,
            )
        await _answer_callback(callback)

    @admin_router.message(Command("services"))
    async def on_services(message: Message) -> None:
        if (
            not message.from_user
            or message.chat.type != ChatType.PRIVATE
        ):
            return
        await clean_and_clear_pending_actor(message.from_user.id)
        await show_services(message, message.from_user.id)

    async def show_services(message: Message, actor_id: int) -> None:
        registry = service_registry()
        if registry is None:
            await _send_dialog(message, "Реестр настроек служений недоступен. "
                "Попробуйте позже или сообщите супер-администратору.",
                parse_mode=None,
            )
            return
        try:
            visible = admin_services(registry, actor_id)
            if len(visible) == 1:
                await send_service_card(message, actor_id, visible[0], visible=visible)
                return
            if not visible:
                await _send_dialog(message, "ℹ️ Вы не назначены администратором служений.",
                    parse_mode=None,
                )
                return
            keyboard = service_selection_keyboard(
                visible, "service_settings"
            )
        except PermissionError as exc:
            await _send_dialog(message, f"❌ {exc}", parse_mode=None)
            return
        except sqlite3.Error:
            debug.exception("Не удалось прочитать список служений")
            await _send_dialog(message, "Не удалось прочитать реестр служений.", parse_mode=None
            )
            return
        await _send_dialog(
            message,
            "📋 Служения\nℹ️ Выберите служение.",
            reply_markup=keyboard,
            _dialog_keyboard_limit=8,
        )

    @admin_router.message(Command("service_settings"))
    async def on_service_settings(message: Message) -> None:
        if not message.from_user or message.chat.type != ChatType.PRIVATE:
            return
        await clean_and_clear_pending_actor(message.from_user.id)
        parts = (message.text or "").split()
        if len(parts) == 1:
            await show_services(message, message.from_user.id)
            return
        await request_service_input(
            message, "service_settings", parts[1]
        )

    @admin_router.message(Command("service_admin_add"))
    async def on_service_admin_add(message: Message) -> None:
        if not message.from_user or message.chat.type != ChatType.PRIVATE:
            return
        await clean_and_clear_pending_actor(message.from_user.id)
        parts = (message.text or "").split()
        if len(parts) == 1:
            await request_service_input(message, "service_admin_add")
            return
        if len(parts) == 2:
            await request_service_input(
                message, "service_admin_add", parts[1]
            )
            return
        if len(parts) not in {3, 4}:
            await _send_dialog(message, "Укажите ID пользователя и необязательный username.",
                parse_mode=None,
            )
            return
        service_id = parts[1]
        try:
            user_id, username = parse_manual_user(" ".join(parts[2:]))
            registry = service_registry()
            if registry is None:
                raise ValueError("Реестр настроек служений недоступен.")
            if not registry.is_super_admin(message.from_user.id):
                raise PermissionError(
                    "Эта команда доступна только супер-администратору."
                )
            service = service_by_id(registry, service_id)
            if service is None:
                raise ValueError("Служение не найдено.")
        except (PermissionError, ValueError) as exc:
            await _send_dialog(message, _status_text(str(exc), "❌"), parse_mode=None)
            return
        except sqlite3.Error:
            debug.exception("Не удалось проверить прямое назначение администратора")
            await _send_dialog(message, "Не удалось проверить служение и права из-за ошибки базы данных.",
                parse_mode=None,
            )
            return
        await ask_user_assignment_confirmation(
            message,
            message.from_user.id,
            service_id,
            "service_admin_add",
            user_id,
            username,
        )

    @admin_router.message(Command("service_admin_remove"))
    async def on_service_admin_remove(message: Message) -> None:
        if not message.from_user or message.chat.type != ChatType.PRIVATE:
            return
        await clean_and_clear_pending_actor(message.from_user.id)
        parts = (message.text or "").split()
        if len(parts) == 1:
            await request_service_input(message, "service_admin_remove")
            return
        if len(parts) == 2:
            await request_service_input(
                message, "service_admin_remove", parts[1]
            )
            return
        if len(parts) != 3:
            await _send_dialog(message, "Лишние параметры. Запустите команду ещё раз.", parse_mode=None)
            return
        service_id, raw_telegram_id = parts[1:]

        removed = []

        def remove_admin(actor_id: int) -> str:
            telegram_id = int(raw_telegram_id)
            registry = service_registry()
            registry.remove_service_admin(actor_id, service_id, telegram_id)
            removed.append(telegram_id)
            return "Администратор служения удалён (если он был назначен)."

        await run_registry_command(message, remove_admin)
        if removed:
            await sync_app_menu(removed[0], removed=True)
        if raw_telegram_id.isdecimal():
            await refresh_user_commands(int(raw_telegram_id))

    @admin_router.message(Command("service_chat"))
    async def on_service_chat(message: Message) -> None:
        if not message.from_user or message.chat.type != ChatType.PRIVATE:
            return
        await clean_and_clear_pending_actor(message.from_user.id)
        parts = (message.text or "").split()
        if len(parts) == 1:
            await request_service_input(message, "service_chat")
            return
        if len(parts) == 2:
            if parts[1] == "off":
                await _send_dialog(message, "Выберите служение в команде /service_chat и нажмите "
                    "«Отключить служение».",
                    parse_mode=None,
                )
                return
            await request_service_input(message, "service_chat", parts[1])
            return
        if len(parts) == 3 and parts[2] == "off":
            service_id = parts[1]
            try:
                await ask_service_disable(message, message.from_user.id, service_id)
            except (PermissionError, ValueError) as exc:
                await _send_dialog(message, f"❌ {exc}", parse_mode=None)
            return
        if len(parts) != 4:
            await _send_dialog(message, "Используйте /service_chat, чтобы выбрать служение и "
                "действие кнопками.",
                parse_mode=None,
            )
            return
        service_id, raw_chat_id, raw_enabled = parts[1:]
        try:
            # Сначала права и формат — запрос в Telegram только админу
            # служения.
            if not is_service_admin(message.from_user.id, service_id):
                raise PermissionError(
                    "Настройки доступны только администратору этого служения."
                )
            if raw_enabled not in {"on", "off"}:
                raise ValueError("Последний параметр должен быть on или off.")
            try:
                chat_id = int(raw_chat_id)
            except ValueError as exc:
                raise ValueError("ID чата должен быть числом.") from exc
            await require_chat_member(message.from_user.id, chat_id)
            if raw_enabled == "off":
                await ask_service_disable(
                    message, message.from_user.id, service_id, group_chat_id=chat_id,
                )
                return
        except (PermissionError, ValueError) as exc:
            await _send_dialog(
                message, _status_text(str(exc), "❌"), parse_mode=None
            )
            return

        def update_chat(actor_id: int) -> str:
            if raw_enabled not in {"on", "off"}:
                raise ValueError("Последний параметр должен быть on или off.")
            chat_id = int(raw_chat_id)
            registry = service_registry()
            registry.set_group_chat(
                actor_id,
                service_id,
                chat_id,
                enabled=raw_enabled == "on",
            )
            if service_id == "assembly":
                context.group_chat_id = chat_id
            return f"Групповой чат и статус служения сохранены.\n\n{_service_topic_hint(service_id)}"

        await run_registry_command(message, update_chat)

    @admin_router.message(Command("service_contact"))
    async def on_service_contact(message: Message) -> None:
        if not message.from_user or message.chat.type != ChatType.PRIVATE:
            return
        await clean_and_clear_pending_actor(message.from_user.id)
        payload = (message.text or "").partition(" ")[2].strip()
        parts = payload.split("|")
        prefix_parts = parts[0].strip().split(maxsplit=1) if parts else []
        details = [field.strip() for field in parts[1:]]
        if not payload:
            await request_service_input(message, "service_contact")
            return
        if len(prefix_parts) == 1 and not details:
            await request_service_input(
                message, "service_contact", prefix_parts[0]
            )
            return
        if len(prefix_parts) != 1 or details:
            await _send_dialog(message, "Ручной ввод задач и ответственных отключён. "
                "Укажите только служение, например /service_contact sound; "
                "задачу и имя нужно выбрать из файла расписания.",
                parse_mode=None,
            )
            return

    @admin_router.message(Command("service_notify"))
    async def on_service_notify(message: Message) -> None:
        if not message.from_user or message.chat.type != ChatType.PRIVATE:
            return
        await invalidate_personal_session(message.from_user.id)
        payload = (message.text or "").partition(" ")[2]
        fields = [field.strip() for field in payload.split("|", 2)]
        if not payload.strip():
            await request_service_input(message, "service_notify")
            return
        if len(fields) == 1:
            service_parts = fields[0].split()
            if len(service_parts) != 1:
                await _send_dialog(message, "ℹ️ Настройки вводятся пошагово; индивидуальные задачи "
                    "выбираются из файла расписания. Используйте "
                    "/service_notify <service_id>.",
                    parse_mode=None,
                )
                return
            await request_service_input(
                message, "service_notify", service_parts[0]
            )
            return
        await _send_dialog(message, "ℹ️ Настройки вводятся пошагово; индивидуальные задачи "
            "выбираются из файла расписания. Используйте /service_notify "
            "<service_id>.",
            parse_mode=None,
        )

    @admin_router.message(Command("cancel"))
    async def on_cancel_service_command(message: Message) -> None:
        if (
            not message.from_user
            or message.chat.type != ChatType.PRIVATE
        ):
            return
        previous = pending_inputs.get(message.from_user.id)
        if (
            previous is not None
            and previous.get("operation") == "service_contact"
            and previous.get("step") in {"await_user", "await_member_name"}
            and (
                previous.get("contact_mode") == "person"
                or previous.get("active_task")
            )
        ):
            # В привязке /cancel отменяет только текущий шаг.
            await return_to_contact_choices(
                message, message.from_user.id, "↩️ Шаг отменён."
            )
            return
        actor = message.from_user.id
        had_request = previous is not None or actor in team_requests or actor in team_confirmations
        if had_request:
            await clean_and_clear_pending_actor(message.from_user.id)
        for request_id, pending in list(pending_shares.items()):
            if pending[0] == message.from_user.id:
                pending_shares.pop(request_id, None)
                had_request = True
        for key in list(pending_admin_confirmations):
            if key[0] == message.from_user.id:
                pending_admin_confirmations.pop(key, None)
                had_request = True
        for key in list(pending_task_choices):
            if pending_task_choices[key][0] == message.from_user.id:
                pending_task_choices.pop(key, None)
                had_request = True
        for key in list(pending_task_pages):
            if pending_task_pages[key][0] == message.from_user.id:
                pending_task_pages.pop(key, None)
                had_request = True
        for key in list(pending_contact_person_choices):
            if pending_contact_person_choices[key][0] == message.from_user.id:
                pending_contact_person_choices.pop(key, None)
                had_request = True
        for key in list(pending_contact_navigation):
            if pending_contact_navigation[key][0] == message.from_user.id:
                pending_contact_navigation.pop(key, None)
                had_request = True
        for key in list(pending_notify_task_choices):
            if pending_notify_task_choices[key][0] == message.from_user.id:
                pending_notify_task_choices.pop(key, None)
                had_request = True
        if not had_request:
            await _send_dialog(message, "ℹ️ Нет активного запроса параметров.", parse_mode=None
            )
            return
        await _send_dialog(message, "✅ Текущий запрос отменён.",
            parse_mode=None,
            reply_markup=ReplyKeyboardRemove(),
        )

    start_menu_items = {
        "service_settings": "📋 Служения",
        "service_notify": "🔔 Напоминания групп",
        "service_contact": "👥 Команда",
        "service_admins": "👤 Администраторы",
        "service_admin_add": "👤 Назначить админа",
        "service_admin_remove": "➖ Снять админа",
        "my_schedule": "📅 Мои служения",
        "my_month": "📆 На месяц",
        "my_notifications": "⏰ Мои уведомления",
        "start": "🏠 Главное меню",
        "system_info": "ℹ️ О системе",
        "system_info_help": "? Справка",
    }

    def start_menu_operations(
        actor_id: int, role: str, linked: bool
    ) -> list[str]:
        operations = []
        # Сверка с Excel, групповой чат и проверка доставки — в карточке
        # служения: их ведут админы служений.
        if role != ROLE_USER:
            operations.extend([
                "service_settings", "service_notify", "service_contact",
            ])
        if role == ROLE_SUPER_ADMIN:
            operations.extend(["service_admins", "system_info"])
        if linked:
            operations.extend(["my_schedule", "my_month", "my_notifications"])
        return operations

    def start_menu_keyboard(
        operations: list[str], *, service_name: str | None = None, team_url=None,
    ) -> InlineKeyboardMarkup | None:
        if not operations:
            return None
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=(
                            f"📋 {service_name}" if operation == "service_settings" and service_name
                            else start_menu_items[operation]
                        ),
                        **({"web_app": WebAppInfo(url=team_url)}
                           if operation == "service_contact" and team_url else {"callback_data": f"menu:{operation}"}),
                    )
                ]
                for operation in operations
            ]
        )

    async def show_system_info(message, actor_id: int, *, owns_screen, help_screen: bool = False):
        if not owns_screen():
            return
        registry = service_registry()
        if registry is None or not registry.is_super_admin(actor_id):
            await _send_dialog(message, "❌ Системная информация доступна только суперадминистратору.",
                               parse_mode=None, _dialog_guard=owns_screen)
            return
        from .system_info import render_system_info
        if help_screen:
            text = (
                "ℹ️ О системе › Справка\n\n"
                "Релиз — ссылка на слитый PR работающей версии бота. "
                "Задачи — issue, явно указанные в описании этого PR. "
                "Маркер установки подтверждается после успешного запуска при выкладке. "
                "Если версии отличаются, обновление ещё не подтверждено или процесс работает с другой сборкой.\n\n"
                "Диск — доступное место, RAM — память, доступная системе, включая освобождаемый кэш. "
                "Время работы узла отсчитывается от запуска операционной системы, а не бота.\n\n"
                "В истории показаны подтверждённые установки, которые наблюдала эта версия диагностики "
                "на этом хосте и в этом окружении. Для старых выпусков сведений может не быть. "
                "«Обновить сведения» только перечитывает информацию и не запускает обновление бота."
            )
            rows = [[InlineKeyboardButton(text="⬅️ К сведениям", callback_data="menu:system_info")]]
        else:
            runtime = getattr(context, "system_info", None)
            data = await asyncio.to_thread(runtime.snapshot, registry) if runtime is not None else {}
            if not owns_screen():
                return
            # Права могли отозвать во время чтения локальных сведений.
            if not registry.is_super_admin(actor_id):
                await _send_dialog(message, "❌ Недостаточно прав.", parse_mode=None,
                                   _dialog_guard=owns_screen)
                return
            text = render_system_info(data, context.timezone)
            rows = [
                [InlineKeyboardButton(text="🔄 Обновить сведения", callback_data="menu:system_info")],
                [InlineKeyboardButton(text="⬅️ К главному меню", callback_data="menu:start"),
                 InlineKeyboardButton(text="? Справка", callback_data="menu:system_info_help")],
            ]
            report_url = getattr(context, "report_url", None)
            if report_url and actor_id == context.admin_id:
                rows.insert(0, [InlineKeyboardButton(
                    text="📊 Журнал напоминаний", web_app=WebAppInfo(url=report_url),
                )])
        await _send_dialog(message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                           parse_mode=None, _dialog_add_button_icons=False,
                           _dialog_keep_rows=True, _dialog_text_limit=2000,
                           _dialog_guard=lambda: owns_screen() and registry.is_super_admin(actor_id))

    async def open_service_admins_menu(
        message: Message, actor_id: int
    ) -> None:
        registry = service_registry()
        if registry is None or not registry.is_super_admin(actor_id):
            await _send_dialog(
                message,
                "❌ Назначать и снимать администраторов может только "
                "супер-администратор.",
                parse_mode=None,
            )
            return
        await _send_dialog(
            message,
            "👤 Администраторы\nℹ️ Назначьте или снимите администратора "
            "служения.",
            reply_markup=start_menu_keyboard(
                ["service_admin_add", "service_admin_remove", "start"]
            ),
            parse_mode=None,
        )

    def start_text(
        actor_id: int, user_name: str, role: str, linked: bool, services: list[dict],
    ) -> str:
        if role == ROLE_SUPER_ADMIN:
            return (
                f"👋 Здравствуйте, {user_name}!\n"
                "Вы — супер-администратор: вам доступны все служения.\n\n"
                "ℹ️ Выберите раздел кнопкой ниже или командой из меню.\n"
                "💡 Новое служение настраивается в его карточке "
                "через «⚙️ Настройки». Затем настройте команду и напоминания групп."
            )
        if role == ROLE_SERVICE_ADMIN:
            names = [service_label(service) for service in services]
            return (
                f"👋 Здравствуйте, {user_name}!\n"
                f"Вы — администратор служений: {', '.join(names)}.\n\n"
                "ℹ️ Выберите раздел кнопкой ниже или командой из меню."
            )
        if linked:
            return (
                f"👋 Здравствуйте, {user_name}!\n"
                "Вы привязаны к расписанию служений. Бот поможет "
                "не пропускать назначения.\n\n"
                "📅 «Мои служения» — ваши назначения на ближайшие недели.\n"
                "⏰ «Мои уведомления» — личные напоминания, по умолчанию "
                "выключены."
            )
        return (
            f"👋 Здравствуйте, {user_name}!\n"
            "Вы пока не привязаны ни к одной задаче в расписании служений.\n\n"
            "ℹ️ Перешлите это сообщение администратору вашего служения — "
            "ему понадобится ваш Telegram ID:\n"
            f"🆔 {ui_code(actor_id)}\n\n"
            "После привязки здесь появятся настройки личных напоминаний."
        )

    def notifications_hint(actor_id: int) -> str:
        """Подсказка на /start: человек может не знать, что личные
        напоминания нужно включить."""
        registry = service_registry()
        try:
            services = registry.get_user_notifications_state(actor_id)[
                "per_service"
            ]
        except (sqlite3.Error, AttributeError):
            debug.exception("Не удалось прочитать личные уведомления для /start")
            services = []
        disabled = [
            service_label(service_by_id(registry, item["service_id"]) or {
                "id": item["service_id"], "name": item["service_id"],
            })
            for item in services if not item["enabled"]
        ]
        if not disabled:
            return (
                "🔔 Личные напоминания включены. Изменить: "
                "«⏰ Мои уведомления» или /my_notifications."
            )
        return (
            f"🔕 Личные напоминания выключены: {', '.join(disabled)}.\n"
            "Включите их, чтобы бот напоминал о ваших задачах: "
            "«⏰ Мои уведомления» ниже или команда /my_notifications."
        )

    @admin_router.message(Command("start"))
    async def on_start(message: Message) -> None:
        if not message.from_user or message.chat.type != ChatType.PRIVATE:
            return
        payload = (message.text or "").split(maxsplit=1)
        if len(payload) == 2 and payload[1].startswith("bind_"):
            await start_team_binding(message, payload[1][5:])
            return
        if len(payload) == 2 and payload[1].startswith(("send_", "repl_", "view_", "texts_")):
            await open_editor_publication(message, payload[1])
            return
        await show_start(message, message.from_user)
        await sync_app_menu(message.from_user.id)

    binding_expired = "Выбор устарел. Откройте карточку участника в «Команде» заново."

    async def start_team_binding(message, token):
        from . import team_telegram

        actor = message.from_user.id
        registry = service_registry()
        entry = (team_telegram.take_link(registry, actor, token)
                 if registry and getattr(context, "team_enabled", False) else None)
        if not entry:
            await _send_dialog(message, binding_expired)
            return
        membership, revision, deadline = entry
        prior = pending_inputs.get(actor)
        if not await clean_and_clear_pending_actor(actor, owns_screen=lambda: pending_inputs.get(actor) is prior):
            return
        try:
            name = team_telegram.check_link(registry, actor, membership, revision)
            request_id = new_share_request_id()
        except (ValueError, PermissionError, sqlite3.Error):
            await _send_dialog(message, binding_expired)
            return
        team_requests[actor] = (request_id, membership, revision, deadline)
        keyboard = ReplyKeyboardMarkup(keyboard=[
            [KeyboardButton(text="Выбрать пользователя", request_users=KeyboardButtonRequestUsers(
                request_id=request_id, user_is_bot=False, max_quantity=1,
                request_name=True, request_username=True,
            ))],
            [KeyboardButton(text="/cancel")],
        ], resize_keyboard=True, one_time_keyboard=True)
        await _send_dialog(message, f"Выберите аккаунт Telegram для «{name}». "
                           "Сначала проверьте личность участника по другому каналу.",
                           reply_markup=keyboard, parse_mode=None)

    async def preview_team_binding(message, request):
        from .team_binding import preview_binding

        actor = message.from_user.id
        _, membership, revision, deadline = request
        users = message.users_shared.users
        try:
            if len(users) != 1 or monotonic() >= deadline or not getattr(context, "team_enabled", False):
                raise ValueError(binding_expired)
            args = (membership, revision, users[0].user_id, users[0].username or "")
            preview = preview_binding(service_registry(), actor, *args)
        except (ValueError, PermissionError, sqlite3.Error) as exc:
            await _send_dialog(message, str(exc) if isinstance(exc, ValueError) else binding_expired,
                               reply_markup=ReplyKeyboardRemove(), parse_mode=None)
            return
        nonce = secrets.token_urlsafe(12)
        team_confirmations[actor] = (nonce, deadline, args, preview["token"])
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Подтвердить смену", callback_data=f"tgbind:y:{nonce}"),
            InlineKeyboardButton(text="Отмена", callback_data=f"tgbind:n:{nonce}"),
        ]])
        await _send_dialog(message, preview["text"], reply_markup=keyboard, parse_mode=None)

    @admin_router.callback_query(F.data.startswith("tgbind:"))
    async def on_team_binding(callback):
        from .team_binding import confirm_binding

        actor = callback.from_user.id
        entry = team_confirmations.get(actor)
        match = re.fullmatch(r"tgbind:([yn]):([a-zA-Z0-9_-]+)", callback.data or "")
        if (not entry or not match or entry[0] != match[2] or not callback.message
                or callback.message.chat.type != ChatType.PRIVATE or callback.message.chat.id != actor
                or not getattr(context, "team_enabled", False)):
            await _answer_callback(callback, binding_expired)
            return
        _, deadline, args, token = team_confirmations.pop(actor)
        result = "Привязка не изменена."
        if match[1] == "y":
            registry = service_registry()
            try:
                async with AsyncExitStack() as stack:
                    for sid in sorted(s["id"] for s in registry.list_services()):
                        guard = readiness.service_lock(sid)
                        if guard.locked():
                            raise ValueError("График обновляется. Повторите смену позже.")
                        await stack.enter_async_context(guard)
                    if monotonic() >= deadline:
                        raise ValueError(binding_expired)
                    confirm_binding(registry, actor, *args, token)
                    registry.profile_generation += 1
                result = "✅ Аккаунт Telegram привязан. История участника сохранена."
            except (ValueError, PermissionError, sqlite3.Error) as exc:
                result = str(exc) if isinstance(exc, ValueError) else binding_expired
        await _answer_callback(callback)
        await _send_dialog(callback.message, result, reply_markup=ReplyKeyboardRemove(), parse_mode=None)

    async def open_editor_publication(message, payload):
        actor_id = message.from_user.id
        pending = pending_inputs.get(actor_id)
        screen = (nav_state.get(actor_id) or {}).get("screen")

        def owns_screen():
            return (pending_inputs.get(actor_id) is pending
                    and (nav_state.get(actor_id) or {}).get("screen") == screen)

        if not await clean_and_clear_pending_actor(actor_id, owns_screen=owns_screen):
            return
        pending = {}
        pending_inputs[actor_id] = pending
        try:
            match = re.fullmatch(r"(send|repl|view|texts)_([0-9]{6})_([a-zA-Z0-9_-]+)", payload)
            if not match or len(payload) > 64 or not getattr(context, "report_url", None):
                raise ValueError("Ссылка устарела. Откройте график в служении.")
            action, month_arg, service_id = match.groups()
            if not is_service_admin(actor_id, service_id):
                raise PermissionError("Недостаточно прав.")
            registry = service_registry()
            service = registry.get_service(service_id)
            if not service or not service.get("enabled", True):
                raise ValueError("Служение недоступно.")
            month = graph_month(month_arg)
            if month is None:
                raise ValueError("Ссылка устарела. Выберите месяц в редакторе заново.")
            if action == "send":
                await show_publication_composer(message, actor_id, service, month, state=pending)
            elif action == "repl":
                await open_replace_dates(message, actor_id, service_id, month=month)
            elif action == "texts":
                await show_readiness_texts(message, service_id, origin=f"{month_arg}.0")
            else:
                mode = service.get("schedule_publication_format", "text")
                back = readiness_button("⬅️ Назад", "month", service_id, f"{month_arg}.0")
                rows = publication_settings_rows(service, month_arg, mode, back)
                await _send_dialog(
                    message, f"⚙️ {service_label(service)} › График › Вид отправки\n\n"
                    "Выберите формат и способ обновления.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                    _dialog_keep_rows=True, _dialog_add_button_icons=False, _dialog_keyboard_limit=7,
                )
            if pending_inputs.get(actor_id) is pending and not pending:
                pending_inputs.pop(actor_id)
            return
        except (ValueError, PermissionError) as exc:
            notice = f"⚠️ {exc}"
        except Exception:
            debug.exception("Не удалось открыть настройки отправки из редактора графика")
            notice = "❌ Не удалось открыть настройки отправки. Вернитесь к графику и повторите."
        if owns_screen():
            pending_inputs.pop(actor_id, None)
            pending = None
            await _send_dialog(message, notice, _dialog_guard=owns_screen)

    async def show_start(message: Message, user: Any) -> None:
        actor_id = user.id
        await clean_and_clear_pending_actor(actor_id)
        user_name = getattr(user, "first_name", None) or "друг"
        try:
            role = user_role(service_registry(), actor_id)
        except sqlite3.Error:
            debug.exception("Ошибка при проверке прав в /start")
            role = ROLE_USER
        linked = is_user_linked(actor_id)
        try:
            services = admin_services(service_registry(), actor_id) if role != ROLE_USER else []
        except sqlite3.Error:
            debug.exception("Ошибка при чтении служений в /start")
            role = ROLE_USER
            services = []
        text = start_text(actor_id, user_name, role, linked, services)
        if linked:
            text += "\n\n" + notifications_hint(actor_id)
        operations = start_menu_operations(actor_id, role, linked)
        team_url = None
        if (services and message.chat.type == ChatType.PRIVATE and getattr(context, "team_enabled", False)
                and context.report_url):
            query = urlencode({"service": services[0]["id"], "scope": "all",
                               "month": datetime.now(context.timezone).strftime("%Y-%m")})
            team_url = f"{context.report_url}team?{query}"
        # После перезапуска бота нижняя клавиатура могла остаться у
        # клиента: /start убирает её, даже если бот о ней не знает.
        nav_state.setdefault(actor_id, {"shown": True, "helpers": []})
        keyboard = start_menu_keyboard(
            operations, service_name=services[0]["name"] if len(services) == 1 else None, team_url=team_url,
        )
        if (message.chat.type == ChatType.PRIVATE and getattr(context, "team_enabled", False)
                and getattr(context, "report_url", None) and service_registry() is not None):
            from .assembly import allowed
            try:
                with service_registry()._connection(notify=False) as db:
                    can_open = allowed(db, actor_id)
            except sqlite3.Error:
                debug.exception("Ошибка при проверке доступа к графику в /start")
                can_open = False
            if can_open:
                link = context.report_url + "editor?" + urlencode({
                    "service": "assembly", "month": datetime.now(context.timezone).strftime("%Y-%m"),
                })
                keyboard = keyboard or InlineKeyboardMarkup(inline_keyboard=[])
                keyboard.inline_keyboard.insert(0, [InlineKeyboardButton(
                    text="График · Собрание", web_app=WebAppInfo(url=link),
                )])
        await _send_dialog(
            message,
            text,
            reply_markup=keyboard,
            _dialog_keyboard_limit=max(6, len(operations)),
        )
        # Меню без кнопок (_send_dialog скрывает навигацию только у экранов
        # с кнопками) — убрать её отдельно.
        await hide_nav_keyboard(message.chat.id, actor_id)
        await refresh_user_commands(actor_id)

    @admin_router.callback_query(F.data.startswith("poster:"))
    async def on_poster_approve(callback: CallbackQuery) -> None:
        from .posters.preview import callback_result
        pub = getattr(getattr(context, "service_registry", None), "poster_publisher", None)
        message = callback.message
        if not message or message.chat.type != ChatType.PRIVATE or message.chat.id != callback.from_user.id:
            await _answer_callback(callback, "Нет доступа.")
            return
        result = (await callback_result(pub, callback.from_user.id, callback.data.partition(":")[2])
                  if pub else "Афиша временно недоступна.")
        try:
            await _answer_callback(callback, result[:190], show_alert=True)
        except (TelegramAPIError, OSError, asyncio.TimeoutError):
            try:
                await message.answer(result, parse_mode=None)
            except (TelegramAPIError, OSError, asyncio.TimeoutError):
                debug.warning("Не удалось ответить на запрос одобрения")
        if result.startswith(("Одобрено", "Уже одобрено")):
            try:
                caption = (message.caption or "").split("\n✅")[0]
                await message.edit_caption(caption=caption[:370] + "\n✅ " + result,
                                           parse_mode=None, reply_markup=None)
            except Exception:
                debug.warning("Не удалось обновить карточку одобренной афиши")

    @admin_router.callback_query(F.data.startswith("preview:"))
    async def on_preview_menu(callback: CallbackQuery) -> None:
        # Old inline keyboards can remain in Telegram after the manual menu is retired.
        await _answer_callback(callback, "Настройка больше не нужна. Кнопка появляется автоматически.")

    @admin_router.callback_query(F.data.startswith("menu:"))
    async def on_start_menu(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback)
            return
        operation = callback.data.partition(":")[2]
        if operation not in start_menu_items:
            await _answer_callback(callback, "⚠️ Меню устарело. Откройте /start.")
            return
        actor_id = callback.from_user.id
        diagnostics = operation in {"system_info", "system_info_help"}
        registry = service_registry()
        def diagnostics_allowed():
            return registry is not None and registry.is_super_admin(actor_id)
        if diagnostics and not diagnostics_allowed():
            await answer_quietly(callback, "❌ Системная информация доступна только суперадминистратору.")
            return
        generation = object()
        screen = (nav_state.get(actor_id) or {}).get("screen")
        expected_pending = pending_inputs.get(actor_id)
        source = getattr(callback.message, "message_id", None)
        def owns_system_request():
            return ((nav_state.get(actor_id) or {}).get("screen") == screen
                    and pending_inputs.get(actor_id) is expected_pending
                    and system_info_requests.get(actor_id) is generation)
        if (diagnostics and isinstance(screen, int) and isinstance(source, int)
                and screen not in screen_parts.get((callback.message.chat.id, source), (source,))):
            await answer_quietly(callback, "⚠️ Этот экран уже устарел.")
            return
        if diagnostics:
            system_info_requests[actor_id] = generation
        await _answer_callback(callback)
        if diagnostics:
            if not owns_system_request():
                return
            if not diagnostics_allowed():
                await answer_quietly(callback, "❌ Недостаточно прав.")
                return
            if not await clean_and_clear_pending_actor(
                actor_id, owns_screen=lambda: owns_system_request() and diagnostics_allowed(),
            ):
                return
            expected_pending = None
            system_info_requests[actor_id] = generation
        else:
            await clean_and_clear_pending_actor(actor_id)
        await clean_previous_menu(callback.message, debug)
        if diagnostics and not owns_system_request():
            return
        if operation == "my_notifications":
            await open_my_notifications(callback.message, actor_id)
        elif operation == "my_schedule":
            await open_my_schedule(callback.message, actor_id)
        elif operation == "my_month":
            await open_my_month(callback.message, actor_id)
        elif operation == "start":
            await show_start(callback.message, callback.from_user)
        elif operation == "service_settings":
            await show_services(callback.message, actor_id)
        elif operation == "service_admins":
            await open_service_admins_menu(callback.message, actor_id)
        elif operation in {"system_info", "system_info_help"}:
            await show_system_info(callback.message, actor_id, owns_screen=owns_system_request,
                                   help_screen=operation == "system_info_help")
        else:
            await request_service_input(
                callback.message, operation, actor_id=actor_id
            )

    @admin_router.callback_query(F.data.startswith(("service:", "hsvc:")))
    async def on_service_selected(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback,)
            return
        callback_parts = callback.data.split(":", 2)
        if len(callback_parts) != 3:
            await _answer_callback(callback,"❌ Некорректный выбор служения.")
            return
        _, operation, service_id = callback_parts
        current_screen = (nav_state.get(callback.from_user.id) or {}).get("screen")
        source = getattr(callback.message, "message_id", None)
        refreshed_cards = refreshed_card_ids.get(callback.from_user.id, {})
        refreshed_service = None
        if isinstance(source, int):
            if operation == "back_to_services" and service_id == "list":
                refreshed_service = next(
                    (sid for sid, mid in refreshed_cards.items() if mid == source), None,
                )
            elif refreshed_cards.get(service_id) == source:
                refreshed_service = service_id
        if refreshed_service is None and (
            callback_parts[0] == "hsvc" or (
                isinstance(current_screen, int) and isinstance(source, int)
                and current_screen not in screen_parts.get((callback.message.chat.id, source), (source,))
            )
        ):
            await _answer_callback(callback, "⚠️ Экран устарел. Откройте настройки заново.")
            return
        actor_id = callback.from_user.id
        original_pending = pending_inputs.get(actor_id)

        def owns_screen():
            return (nav_state.get(actor_id) or {}).get("screen") == current_screen

        if refreshed_service is not None:
            refreshed_cards.pop(refreshed_service)
        if original_pending is not None:
            cleared = await clean_and_clear_pending_actor(
                actor_id, owns_screen=lambda: owns_screen() and pending_inputs.get(actor_id) is original_pending,
            )
            if not cleared:
                await _answer_callback(callback, "⚠️ Экран устарел. Откройте настройки заново.")
                return
        if original_pending is None or refreshed_service is not None:
            await clean_previous_menu(callback.message, debug)
        if not owns_screen() or actor_id in pending_inputs:
            await _answer_callback(callback, "⚠️ Экран устарел. Откройте настройки заново.")
            return
        if operation == "back_to_services":
            await show_services(callback.message, actor_id)
            await _answer_callback(callback,)
            return
        max_confirm_token = operation.removeprefix("maxok_") if operation.startswith("maxok_") else None
        if max_confirm_token is not None:
            operation = "service_max_confirm"
        if operation not in {
            "service_settings",
            "service_tg",
            "service_max",
            "service_max_confirm",
            "service_chat_help",
            "service_setup",
            "service_excel",
            "service_help",
            "edit_notify",
            "service_admin_add",
            "service_admin_remove",
            "service_chat",
            "service_chat_set",
            "service_chat_disable",
            "service_enable",
            "service_contact",
            "service_sync",
            "service_notify",
            "service_reminders",
            "service_reminder_summary",
            "service_replace",
            "test_notify",
        }:
            await _answer_callback(callback,"❌ Неизвестное действие.")
            return
        registry = service_registry()
        if registry is None:
            await _send_dialog(callback.message, "Реестр настроек служений недоступен. Попробуйте позже.",
                parse_mode=None,
            )
            await _answer_callback(callback,)
            return
        try:
            service = service_by_id(registry, service_id)
            if service is None:
                raise ValueError("Служение не найдено.")
            if operation == "service_settings":
                await send_service_card(
                    callback.message, callback.from_user.id, service
                )
            elif operation == "service_reminders":
                if not is_service_admin(callback.from_user.id, service_id):
                    raise PermissionError(
                        "Настройки доступны только администратору этого служения."
                    )
                await show_service_reminder_choices(
                    callback.message, callback.from_user.id, service_id
                )
            elif operation == "service_reminder_summary":
                if not is_service_admin(callback.from_user.id, service_id):
                    raise PermissionError(
                        "Настройки доступны только администратору этого служения."
                    )
                pending_inputs[callback.from_user.id] = {
                    "operation": "personal_summary", "service_id": service_id,
                }
                await show_personal_reminder_summary(
                    callback.message,
                    callback.from_user.id,
                    service_id,
                    f"service:service_reminders:{service_id}",
                )
            elif operation == "service_setup":
                if not is_service_admin(callback.from_user.id, service_id):
                    raise PermissionError(
                        "Настройки доступны только администратору этого служения."
                    )
                await show_service_setup(
                    callback.message, callback.from_user.id, service,
                )
            elif operation == "service_excel":
                if not is_service_admin(callback.from_user.id, service_id):
                    raise PermissionError(
                        "Настройки доступны только администратору этого служения."
                    )
                await show_excel_schedule(
                    callback.message, callback.from_user.id, service
                )
            elif operation == "service_help":
                visible = admin_services(registry, actor_id)
                if not any(item["id"] == service_id for item in visible):
                    raise PermissionError("Недостаточно прав.")
                help_text = SERVICE_HELP
                if len(visible) > 1:
                    help_text += "\n\n⬅️ К списку служений — выбрать другое служение."
                await _send_dialog(
                    callback.message,
                    help_text,
                    _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(
                            text="⬅️ К служению",
                            callback_data=f"service:service_settings:{service_id}",
                        )
                    ]]),
                    parse_mode=None,
                )
            elif operation == "service_replace":
                if not is_service_admin(callback.from_user.id, service_id):
                    raise PermissionError(
                        "Замена доступна только администратору этого служения."
                    )
                await open_replace_dates(
                    callback.message, callback.from_user.id, service_id
                )
            elif operation in {"edit_notify", "service_notify"}:
                if not is_service_admin(
                    callback.from_user.id, service_id
                ):
                    raise PermissionError(
                        "Настройки доступны только администратору этого служения."
                    )
                await ask_for_service_parameters(
                    callback.message,
                    callback.from_user.id,
                    "service_notify",
                    service_id,
                    service_label(service),
                )
            elif operation in {
                "service_chat", "service_tg", "service_max", "service_max_confirm", "service_chat_help",
            }:
                actor_id = callback.from_user.id
                if not is_service_admin(actor_id, service_id):
                    raise PermissionError(
                        "Настройки доступны только администратору этого служения."
                    )
                back = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                    text="⬅️ К групповому чату", callback_data=f"service:service_chat:{service_id}",
                )]])
                if operation == "service_chat":
                    await show_group_chat_settings(callback.message, actor_id, service)
                elif operation == "service_tg":
                    await _send_dialog(
                        callback.message, f"📡 {service_label(service)} › Групповой чат › Telegram",
                        reply_markup=service_chat_keyboard(service_id, actor_id), parse_mode=None,
                    )
                elif operation == "service_chat_help":
                    await _send_dialog(
                        callback.message,
                        "Групповые чаты получают утверждённые графики, изменения и напоминания. "
                        "Выберите Telegram или MAX, чтобы назначить чат. Чтобы заменить чат MAX, "
                        "отправьте новый код и подтвердите замену здесь.",
                        reply_markup=back, parse_mode=None,
                    )
                elif registry.max_client is None:
                    await show_group_chat_settings(
                        callback.message, actor_id, service,
                        "MAX сейчас недоступен. Обратитесь к суперадминистратору.",
                    )
                elif operation == "service_max":
                    if registry.pending_max_link(actor_id, service_id):
                        await show_group_chat_settings(callback.message, actor_id, service)
                        await _answer_callback(callback)
                        return
                    link_code = registry.issue_max_link_code(actor_id, service_id)
                    await _send_dialog(
                        callback.message,
                        f"📡 {service_label(service)} › Назначить чат MAX\n\n"
                        "Добавьте бота в общий чат MAX и назначьте его администратором.\n"
                        f"Отправьте в этом чате команду {ui_code('/here ' + link_code)}.\n"
                        "Код действует 10 минут."
                        + ("\nВернитесь к групповому чату здесь и подтвердите замену."
                           if service.get("max_chat_id") else ""),
                        reply_markup=back, parse_mode=None,
                    )
                else:
                    async with readiness.service_lock(service_id):
                        if not owns_screen() or actor_id in pending_inputs:
                            await _answer_callback(callback, "⚠️ Экран устарел. Откройте настройки заново.")
                            return
                        registry.confirm_max_link(actor_id, service_id, max_confirm_token)
                    await show_group_chat_settings(
                        callback.message, actor_id, service, "Чат MAX заменён.",
                    )
            elif operation == "service_chat_set":
                if not is_service_admin(callback.from_user.id, service_id):
                    raise PermissionError(
                        "Настройки доступны только администратору этого служения."
                    )
                await ask_for_service_parameters(
                    callback.message,
                    callback.from_user.id,
                    "service_chat",
                    service_id,
                    service_label(service),
                )
            elif operation == "service_enable":
                if not is_service_admin(callback.from_user.id, service_id):
                    raise PermissionError("Недостаточно прав.")
                if service.get("max_chat_id") is None and service.get("group_chat_id") is None:
                    raise ValueError("Сначала назначьте групповой чат.")
                registry.set_service_enabled(callback.from_user.id, service_id, True)
                await show_group_chat_settings(callback.message, callback.from_user.id, service, "✅ Служение включено.")
            elif operation == "service_chat_disable":
                await ask_service_disable(
                    callback.message, callback.from_user.id, service_id,
                )
            elif operation == "test_notify":
                if not is_service_admin(callback.from_user.id, service_id):
                    raise PermissionError(
                        "Проверка доставки доступна только администратору "
                        "этого служения."
                    )
                rows = []
                if service["group_chat_id"] is not None:
                    rows.append([
                        InlineKeyboardButton(
                            text="Проверить отправку в групповой чат",
                            callback_data=(
                                f"test_action:group:{service_id}"
                            ),
                        )
                    ])
                rows.append([
                    InlineKeyboardButton(
                        text="Показать тексты админу",
                        callback_data=f"test_action:preview:{service_id}",
                    )
                ])
                rows.append([
                    InlineKeyboardButton(
                        text="⬅️ К групповому чату",
                        callback_data=f"service:service_chat:{service_id}",
                    )
                ])
                await _send_dialog(callback.message, f"{service_label(service)}: выберите проверку.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                    parse_mode=None,
                )
            elif operation == "service_sync":
                if not is_service_admin(callback.from_user.id, service_id):
                    raise PermissionError(
                        "Настройки доступны только администратору этого служения."
                    )
                await ask_for_service_parameters(
                    callback.message,
                    callback.from_user.id,
                    "service_sync",
                    service_id,
                    service_label(service),
                )
            else:
                if operation in ADMIN_OPERATIONS:
                    if not registry.is_super_admin(callback.from_user.id):
                        raise PermissionError(
                            "Назначать и снимать администраторов может только "
                            "супер-администратор."
                        )
                elif not is_service_admin(callback.from_user.id, service_id):
                    raise PermissionError(
                        "Настройки доступны только администратору этого служения."
                    )
                if operation == "service_admin_add":
                    await offer_user_selection(
                        callback.message,
                        callback.from_user.id,
                        service_id,
                    )
                else:
                    await ask_for_service_parameters(
                        callback.message,
                        callback.from_user.id,
                        operation,
                        service_id,
                        service_label(service),
                    )
        except (PermissionError, ValueError) as exc:
            await _send_dialog(callback.message, _status_text(str(exc), "❌"), parse_mode=None
            )
        except sqlite3.Error:
            debug.exception("Не удалось обработать выбор служения")
            await _send_dialog(callback.message, "Не удалось прочитать реестр служений.", parse_mode=None
            )
        await _answer_callback(callback,)

    @admin_router.callback_query(F.data.startswith("notify_rule:"))
    async def on_notification_rule_action(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback,)
            return
        parts = callback.data.split(":")
        if len(parts) not in {4, 5}:
            await _answer_callback(callback,"⚠️ Настройка устарела.")
            return
        _, action, service_id, session_id, *raw_id = parts
        pending = pending_inputs.get(callback.from_user.id)
        if (
            pending is None
            or pending.get("operation") != "service_notify"
            or pending.get("service_id") != service_id
            or pending.get("session_id") != session_id
        ):
            await _answer_callback(callback,"⚠️ Настройка устарела.")
            return
        step = pending.get("step")
        allowed_steps = {
            "root_back": {"reminder_menu"},
            "back": {"reminder_options", "reminder_delete"},
            "add": {"reminder_menu"},
            "edit": {"reminder_menu"},
            "days": {"reminder_options"},
            "time": {"reminder_options"},
            "delete_prompt": {"reminder_menu"},
            "delete": {"reminder_delete"},
        }
        if step not in allowed_steps.get(action, set()):
            await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
            return
        try:
            if not is_service_admin(callback.from_user.id, service_id):
                await _answer_callback(callback,"❌ Недостаточно прав.")
                return
        except sqlite3.Error:
            debug.exception("Не удалось проверить права на расписание уведомлений")
            await _answer_callback(callback,"❌ Не удалось проверить права.")
            return

        reminder_id = None
        if raw_id:
            try:
                reminder_id = int(raw_id[0])
            except ValueError:
                await _answer_callback(callback,"❌ Некорректный идентификатор.")
                return
        reminder = next(
            (
                item for item in pending["reminders"]
                if item.get("id") == reminder_id
                or item.get("draft_id") == reminder_id
            ),
            None,
        )
        if action == "root_back":
            await show_notification_settings_menu(
                callback.message, callback.from_user.id, service_id
            )
        elif action == "back":
            await show_reminder_rules_menu(
                callback.message, callback.from_user.id, service_id
            )
        elif action == "add":
            if any(
                item.get("id") is None and not item.get("complete")
                for item in pending["reminders"]
            ):
                await _answer_callback(callback,
                    "Сначала завершите настройку нового уведомления."
                )
                return
            pending["reminders"].append(
                {
                    "id": None,
                    "draft_id": min(
                        (
                            item["draft_id"]
                            for item in pending["reminders"]
                            if item.get("id") is None
                        ),
                        default=0,
                    ) - 1,
                    "reminder_days": 1,
                    "reminder_time": "18:00",
                    "complete": False,
                }
            )
            pending["active_reminder_id"] = pending["reminders"][-1][
                "draft_id"
            ]
            pending["reminder_operation"] = "add"
            pending["step"] = "reminder_days"
            await _send_dialog(callback.message, "Введите число дней до события для нового уведомления "
                "(от 0 до 6).",
                reply_markup=notification_edit_controls(
                    service_id, session_id
                ),
                parse_mode=None,
            )
        elif action == "edit" and reminder is not None:
            pending["step"] = "reminder_options"
            buttons = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"📅 Дни: {reminder['reminder_days']}",
                            callback_data=(
                                f"notify_rule:days:{service_id}:"
                                f"{session_id}:{reminder_id}"
                            ),
                        ),
                        InlineKeyboardButton(
                            text=f"🕒 Время: {reminder['reminder_time']}",
                            callback_data=(
                                f"notify_rule:time:{service_id}:"
                                f"{session_id}:{reminder_id}"
                            ),
                        ),
                    ],
                    [
                        InlineKeyboardButton(
                            text="⬅️ К списку",
                            callback_data=(
                                f"notify_rule:back:{service_id}:{session_id}"
                            ),
                        )
                    ],
                ]
            )
            await _send_dialog(callback.message, "Выберите параметр уведомления для изменения.",
                reply_markup=buttons,
                parse_mode=None,
            )
        elif action in {"days", "time"} and reminder is not None:
            pending["active_reminder_id"] = reminder_id
            pending["reminder_operation"] = "edit"
            pending["active_reminder_original"] = {
                "reminder_days": reminder["reminder_days"],
                "reminder_time": reminder["reminder_time"],
            }
            pending["step"] = f"reminder_{action}"
            prompt = (
                f"Введите число дней до события от 0 до 6. "
                f"Текущее значение: {reminder['reminder_days']}."
                if action == "days"
                else "Введите время в формате HH:MM, например 09:00. "
                f"Текущее значение: {reminder['reminder_time']}."
            )
            await _send_dialog(callback.message, prompt,
                reply_markup=notification_edit_controls(
                    service_id, session_id
                ),
                parse_mode=None,
            )
        elif action == "delete_prompt" and reminder is not None:
            pending["step"] = "reminder_delete"
            buttons = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="🗑 Да, удалить",
                            callback_data=(
                                f"notify_rule:delete:{service_id}:"
                                f"{session_id}:{reminder_id}"
                            ),
                        ),
                        InlineKeyboardButton(
                            text="Отмена",
                            callback_data=(
                                f"notify_rule:back:{service_id}:{session_id}"
                            ),
                        ),
                    ]
                ]
            )
            await _send_dialog(callback.message, f"Удалить уведомление за {reminder['reminder_days']} дн. "
                f"в {reminder['reminder_time']}?",
                reply_markup=buttons,
                parse_mode=None,
            )
        elif action == "delete" and reminder is not None:
            pending["reminders"].remove(reminder)
            pending["step"] = "menu"
            await show_reminder_rules_menu(
                callback.message, callback.from_user.id, service_id
            )
        else:
            await _answer_callback(callback,"⚠️ Настройка устарела.")
            return
        await _answer_callback(callback,)

    @admin_router.callback_query(F.data.startswith("notify_back:"))
    async def on_notification_edit_back(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback)
            return
        parts = callback.data.split(":", 2)
        if len(parts) != 3:
            await _answer_callback(callback, "⚠️ Настройка устарела.")
            return
        _, service_id, session_id = parts
        actor_id = callback.from_user.id
        pending = pending_inputs.get(actor_id)
        if (
            pending is None
            or pending.get("operation") != "service_notify"
            or pending.get("service_id") != service_id
            or pending.get("session_id") != session_id
        ):
            await _answer_callback(callback, "⚠️ Настройка устарела.")
            return
        try:
            if not is_service_admin(actor_id, service_id):
                await _answer_callback(callback, "❌ Недостаточно прав.")
                return
        except sqlite3.Error:
            debug.exception("Не удалось проверить доступ к настройкам")
            await _answer_callback(callback, "❌ Не удалось проверить права.")
            return

        step = pending.get("step")
        if step in GROUP_REMINDER_NEW_STEPS:
            pending.pop("group_reminder_draft", None)
            await show_reminder_rules_menu(
                callback.message, actor_id, service_id
            )
        elif step in {
            "group_reminder_days",
            "group_reminder_time",
            "group_reminder_text",
            "group_reminder_period_input",
        }:
            input_info = pending.get("group_reminder_input")
            if input_info is None:
                await _answer_callback(callback, "⚠️ Нет активного шага для отмены.")
                return
            pending.pop("group_reminder_input", None)
            await enter_group_reminder_card(
                callback.message,
                actor_id,
                service_id,
                input_info["reminder_id"],
            )
        elif step == "group_default_text":
            pending["step"] = "default_template"
            await enter_default_template(
                callback.message, actor_id, service_id
            )
        elif step == "admin_report_text":
            await enter_admin_report_template(
                callback.message, actor_id, service_id
            )
        elif step in {"reminder_days", "reminder_time"}:
            active_id = pending.get("active_reminder_id")
            reminder = next(
                (
                    item for item in pending["reminders"]
                    if item.get("id") == active_id
                    or item.get("draft_id") == active_id
                ),
                None,
            )
            if pending.get("reminder_operation") == "add":
                if reminder is not None:
                    pending["reminders"].remove(reminder)
            elif reminder is not None:
                original = pending.get("active_reminder_original", {})
                reminder.update(original)
            pending.pop("active_reminder_original", None)
            pending.pop("active_reminder_id", None)
            pending.pop("reminder_operation", None)
            pending["step"] = "menu"
            await show_reminder_rules_menu(callback.message, actor_id, service_id)
        elif step == "notify_template":
            pending.pop("active_task", None)
            pending["step"] = "choose_notify_task"
            await send_task_choices_page(
                callback.message, actor_id, service_id, "service_notify"
            )
        elif step in {"days", "time", "group_template"}:
            pending["step"] = "menu"
            await show_notification_settings_menu(
                callback.message, actor_id, service_id
            )
        else:
            await _answer_callback(callback, "⚠️ Нет активного шага для отмены.")
            return
        await _answer_callback(callback, "Изменения шага отменены")

    @admin_router.callback_query(F.data.startswith("notify_edit:"))
    async def on_notification_setting_edit(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback,)
            return
        parts = callback.data.split(":", 3)
        if len(parts) != 4:
            await _answer_callback(callback,"⚠️ Настройка устарела. Запустите её заново.")
            return
        _, field, service_id, session_id = parts
        registry = service_registry()
        if registry is None:
            await _answer_callback(callback,"❌ Реестр настроек недоступен.")
            return
        try:
            has_access = is_service_admin(
                callback.from_user.id, service_id
            )
        except sqlite3.Error:
            debug.exception(
                "Не удалось проверить права на изменение настроек служения"
            )
            await _answer_callback(callback,"❌ Не удалось проверить права.")
            return
        if not has_access:
            await _answer_callback(callback,"❌ Недостаточно прав.")
            return
        pending = pending_inputs.get(callback.from_user.id)
        if (
            pending is None
            or pending.get("operation") != "service_notify"
            or pending.get("service_id") != service_id
            or pending.get("session_id") != session_id
            or pending.get("step") != "menu"
        ):
            await _answer_callback(callback,"⚠️ Настройка устарела. Запустите её заново.")
            return
        await begin_notification_edit(
            callback.message, callback.from_user.id, service_id, field
        )
        await _answer_callback(callback,)

    @admin_router.callback_query(F.data.startswith("notify_finish:"))
    async def on_notification_setting_finish(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback,)
            return
        parts = callback.data.split(":", 2)
        if len(parts) != 3:
            await _answer_callback(callback,"⚠️ Настройка устарела. Запустите её заново.")
            return
        _, service_id, session_id = parts
        pending = pending_inputs.get(callback.from_user.id)
        try:
            has_access = is_service_admin(
                callback.from_user.id, service_id
            )
        except sqlite3.Error:
            debug.exception(
                "Не удалось проверить права на сохранение настроек служения"
            )
            await _answer_callback(callback,"❌ Не удалось проверить права.")
            return
        if not has_access:
            await _answer_callback(callback,"❌ Недостаточно прав.")
            return
        if (
            pending is None
            or pending.get("operation") != "service_notify"
            or pending.get("service_id") != service_id
            or pending.get("session_id") != session_id
            or pending.get("step") != "menu"
        ):
            await _answer_callback(callback,"⚠️ Настройка устарела. Запустите её заново.")
            return
        await save_notification_setup(
            callback.message, callback.from_user.id
        )
        await _answer_callback(callback,)

    @admin_router.callback_query(F.data.startswith("notify_cancel:"))
    async def on_notification_setting_cancel(callback: CallbackQuery) -> None:
        if not callback.from_user or not callback.message:
            await _answer_callback(callback,)
            return
        parts = callback.data.split(":", 2)
        if len(parts) != 3:
            await _answer_callback(callback,"⚠️ Настройка устарела.")
            return
        _, service_id, session_id = parts
        pending = pending_inputs.get(callback.from_user.id)
        if (
            callback.message.chat.type != ChatType.PRIVATE
            or pending is None
            or pending.get("operation") != "service_notify"
            or pending.get("service_id") != service_id
            or pending.get("session_id") != session_id
            or pending.get("step") != "menu"
        ):
            await _answer_callback(callback,"⚠️ Настройка устарела.")
            return
        try:
            if not is_service_admin(callback.from_user.id, service_id):
                await _answer_callback(callback, "❌ Недостаточно прав.")
                return
            service = service_by_id(service_registry(), service_id)
            if service is None:
                raise ValueError("Служение не найдено.")
            await clean_and_clear_pending_actor(callback.from_user.id)
            await send_service_card(
                callback.message, callback.from_user.id, service
            )
        except (PermissionError, ValueError) as exc:
            await _answer_callback(callback, f"❌ {exc}")
            return
        except sqlite3.Error:
            debug.exception("Не удалось открыть карточку после закрытия настройки")
            await _answer_callback(callback, "❌ Не удалось открыть служение.")
            return
        await _answer_callback(callback,)

    @admin_router.callback_query(
        F.data.startswith("service_admin_confirm:")
        | F.data.startswith("service_admin_cancel:")
        | F.data.startswith("service_contact_confirm:")
        | F.data.startswith("service_contact_cancel:")
    )
    async def on_shared_admin_confirmation(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback,)
            return
        parts = callback.data.split(":")
        if len(parts) != 4:
            await _answer_callback(callback,"❌ Некорректное подтверждение.")
            return
        action, service_id, raw_user_id, confirmation_id = parts
        action_type = action.rsplit("_", 1)[1]
        try:
            user_id = int(raw_user_id)
        except ValueError:
            await _answer_callback(callback,"❌ Некорректный Telegram ID.")
            return
        key = (callback.from_user.id, service_id, user_id)
        selected_user = pending_admin_confirmations.get(key)
        expected_prefix = (
            "service_admin"
            if selected_user and selected_user[0] == "service_admin_add"
            else "service_contact"
        )
        if (
            selected_user is None
            or selected_user[0] not in {"service_admin_add", "service_contact"}
            or selected_user[5] != confirmation_id
            or action.rsplit("_", 1)[0] != expected_prefix
        ):
            await _answer_callback(callback,"⚠️ Запрос устарел. Начните команду заново.")
            return
        pending_admin_confirmations.pop(key, None)
        (
            operation,
            task,
            contact_name,
            selected_display_name,
            username,
            _,
            expected_membership,
        ) = selected_user
        if action_type == "cancel":
            if operation == "service_admin_add":
                await _send_dialog(
                    callback.message,
                    "Изменение отменено. Выберите пользователя заново.",
                    parse_mode=None,
                )
                await offer_user_selection(
                    callback.message,
                    callback.from_user.id,
                    service_id,
                )
            elif not task:
                await send_member_choices(
                    callback.message,
                    callback.from_user.id,
                    service_id,
                    (pending_inputs.get(callback.from_user.id) or {}).get(
                        "member_page", 0
                    ),
                    notice="✅ Назначение отменено.",
                )
            else:
                contact_pending = pending_inputs.get(callback.from_user.id)
                if contact_pending is not None:
                    contact_pending["step"] = "choose_contact_person"
                    contact_pending.pop("active_contact_name", None)
                await offer_contact_name_choices(
                    callback.message,
                    callback.from_user.id,
                    service_id,
                    task or "",
                    notice="✅ Назначение отменено.",
                )
            await _answer_callback(callback,)
            return
        registry = service_registry()
        if registry is None:
            if operation == "service_admin_add":
                await _send_dialog(callback.message, "Реестр настроек служений недоступен.",
                    parse_mode=None,
                )
            elif not task:
                await _send_dialog(
                    callback.message,
                    "Реестр настроек служений недоступен.",
                    parse_mode=None,
                )
            else:
                contact_pending = pending_inputs.get(callback.from_user.id)
                if contact_pending is not None:
                    contact_pending["step"] = "choose_contact_person"
                    contact_pending.pop("active_contact_name", None)
                await offer_contact_name_choices(
                    callback.message,
                    callback.from_user.id,
                    service_id,
                    task or "",
                    notice="Реестр настроек служений недоступен.",
                )
            await _answer_callback(callback,)
            return
        response = ""
        assignment_saved = False
        try:
            if operation == "service_admin_add":
                registry.add_service_admin(
                    callback.from_user.id, service_id, user_id, username or "",
                    selected_display_name or "",
                )
            elif not task:
                member_tasks = sorted(
                    schedule_task
                    for schedule_task, task_info in (
                        pending_inputs.get(callback.from_user.id) or {}
                    ).get("schedule_assignments", {}).items()
                    if not task_is_informational(task_info)
                    and contact_name in task_assignment_names(task_info)
                )
                registry.bind_service_member(
                    callback.from_user.id,
                    service_id,
                    contact_name or "",
                    user_id,
                    username or "",
                    tasks=member_tasks,
                    from_assignment=True, expected_membership=expected_membership,
                )
            else:
                registry.set_responsible_contact(
                    callback.from_user.id,
                    service_id,
                    task or "",
                    contact_name or f"Пользователь {user_id}",
                    user_id,
                    username,
                    from_assignment=True, expected_membership=expected_membership,
                )
        except (PermissionError, ValueError) as exc:
            response = str(exc)
        except sqlite3.Error:
            debug.exception("Не удалось сохранить выбор пользователя")
            response = (
                "Не удалось сохранить выбор из-за ошибки базы данных."
            )
        else:
            assignment_saved = True
            display_name = selected_display_name or f"Пользователь {user_id}"
            if operation == "service_admin_add":
                await sync_app_menu(user_id)
                await refresh_user_commands(user_id)
                response = (
                    f"{display_name}"
                    + (f" (@{username})" if username else "")
                    + " назначен администратором служения."
                )
            elif not task:
                response = (
                    f"«{contact_name}» связан с {display_name}"
                    + (f" (@{username})" if username else "")
                    + " во всех задачах служения."
                )
            else:
                response = (
                    f"Ответственный «{contact_name}» из файла расписания "
                    f"связан с {display_name}"
                    + (f" (@{username})" if username else "")
                    + f" для задачи «{task}» и других задач этого имени."
                )
        if operation == "service_admin_add":
            await clean_and_clear_pending_actor(callback.from_user.id)
            await _send_dialog(callback.message, _status_text(
                    response, "✅" if assignment_saved else "❌"
                ),
                reply_markup=(
                    service_result_keyboard(service_id)
                    if assignment_saved
                    else None
                ),
                parse_mode=None,
            )
        elif not task:
            contact_pending = pending_inputs.get(callback.from_user.id)
            if contact_pending is not None and assignment_saved:
                try:
                    contacts = registry.list_responsible_contacts(
                        callback.from_user.id, service_id
                    )
                except (PermissionError, ValueError, sqlite3.Error):
                    debug.exception("Не удалось обновить список привязок")
                else:
                    contact_pending["registered_contacts"] = {}
                    for contact in contacts:
                        contact_pending["registered_contacts"].setdefault(
                            contact["task"], []
                        ).append(contact)
            await send_member_choices(
                callback.message,
                callback.from_user.id,
                service_id,
                (contact_pending or {}).get("member_page", 0),
                notice=_status_text(
                    response, "✅" if assignment_saved else "❌"
                ),
            )
        else:
            contact_pending = pending_inputs.get(callback.from_user.id)
            if contact_pending is not None:
                if assignment_saved:
                    registered = contact_pending.setdefault(
                        "registered_contacts", {}
                    ).setdefault(task or "", [])
                    registered[:] = [
                        item for item in registered
                        if (
                            item["name"] != contact_name
                            and item["telegram_id"] != user_id
                        )
                    ]
                    registered.append(
                        {
                            "task": task,
                            "name": contact_name,
                            "telegram_id": user_id,
                            "username": username or "",
                        }
                    )
                contact_pending["step"] = "choose_contact_person"
                contact_pending.pop("active_contact_name", None)
            if task:
                await offer_contact_name_choices(
                    callback.message,
                    callback.from_user.id,
                    service_id,
                    task,
                    notice=response,
                )
        await _answer_callback(callback,)

    @admin_router.callback_query(F.data.startswith("task_page:"))
    async def on_task_page(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback,)
            return
        token = callback.data.partition(":")[2]
        selection = pending_task_pages.pop(token, None)
        if selection is None or selection[0] != callback.from_user.id:
            await _answer_callback(callback,"⚠️ Список устарел. Запустите команду заново.")
            return
        _, operation, service_id, page = selection
        pending = pending_inputs.get(callback.from_user.id)
        expected_step = {
            "service_contact": "choose_task",
            "service_notify": "choose_notify_task",
        }.get(operation)
        if (
            expected_step is None
            or pending is None
            or pending.get("operation") != operation
            or pending.get("service_id") != service_id
            or pending.get("step") != expected_step
        ):
            await _answer_callback(callback,"⚠️ Список устарел. Запустите команду заново.")
            return
        await send_task_choices_page(
            callback.message,
            callback.from_user.id,
            service_id,
            operation,
            page,
        )
        await _answer_callback(callback,)

    @admin_router.callback_query(F.data.startswith("contact_person:"))
    async def on_contact_person_choice(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback,)
            return
        token = callback.data.partition(":")[2]
        selection = pending_contact_person_choices.pop(token, None)
        pending = pending_inputs.get(callback.from_user.id)
        member_mode = selection is not None and selection[2] is None
        if (
            selection is None
            or selection[0] != callback.from_user.id
            or pending is None
            or pending.get("operation") != "service_contact"
            or pending.get("service_id") != selection[1]
            or (
                member_mode
                and (
                    pending.get("step") != "choose_member"
                    or selection[3] not in pending.get("member_names", [])
                )
            )
            or (
                not member_mode
                and (
                    pending.get("step") != "choose_contact_person"
                    or pending.get("active_task") != selection[2]
                    or selection[3]
                    not in task_assignment_names(
                        pending.get("schedule_assignments", {}).get(
                            selection[2], []
                        )
                    )
                )
            )
        ):
            await _answer_callback(callback,"⚠️ Выбор устарел. Начните команду заново.")
            return
        try:
            if member_mode:
                # Человек из «Состава» — карточка: Telegram, задачи, удаление.
                await show_member_card(
                    callback.message, callback.from_user.id, selection[1],
                    selection[3],
                )
            else:
                await offer_contact_user_selection(
                    callback.message,
                    callback.from_user.id,
                    selection[1],
                    selection[2],
                    selection[3],
                )
        except ValueError as exc:
            await _send_dialog(callback.message, _status_text(str(exc), "❌"), parse_mode=None
            )
        except sqlite3.Error:
            debug.exception(
                "Не удалось создать запрос выбора ответственного"
            )
            await _send_dialog(callback.message, "Не удалось открыть выбор пользователя из-за ошибки базы.",
                parse_mode=None,
            )
        await _answer_callback(callback,)

    @admin_router.callback_query(F.data.startswith("contact_nav:"))
    async def on_contact_navigation(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback,)
            return
        token = callback.data.partition(":")[2]
        selection = pending_contact_navigation.pop(token, None)
        pending = pending_inputs.get(callback.from_user.id)
        if (
            selection is None
            or selection[0] != callback.from_user.id
            or pending is None
            or pending.get("operation") != "service_contact"
            or pending.get("service_id") != selection[1]
            or pending.get("step")
            not in CONTACT_NAVIGATION_STEPS[selection[2].partition(":")[0]]
        ):
            await _answer_callback(callback,"⚠️ Выбор устарел. Начните команду заново.")
            return
        _, service_id, action = selection
        if action.startswith("overview:"):
            await send_contact_overview(
                callback.message,
                callback.from_user.id,
                service_id,
                int(action.partition(":")[2]),
            )
        elif action == "edit":
            await send_member_choices(
                callback.message, callback.from_user.id, service_id
            )
        elif action.startswith("members:"):
            await send_member_choices(
                callback.message,
                callback.from_user.id,
                service_id,
                int(action.partition(":")[2]),
            )
        elif action in {"summary:current", "summary:next"}:
            try:
                await show_member_summary(
                    callback.message, callback.from_user.id, service_id,
                    action.partition(":")[2],
                )
            except PermissionError:
                await _answer_callback(callback, "❌ Недостаточно прав.")
                return
            except sqlite3.Error:
                debug.exception("Не удалось построить сводку ответственных")
                await _answer_callback(callback, "❌ Не удалось прочитать график.")
                return
        elif action == "add_member":
            pending["step"] = "await_member_name"
            await _send_dialog(
                callback.message,
                "➕ Новый участник\n"
                "ℹ️ Отправьте имя так, как оно записано в графике, например "
                "«Иван Петров». Затем выберите его Telegram.",
                reply_markup=ReplyKeyboardMarkup(
                    keyboard=[[KeyboardButton(text=CONTACT_BACK_TEXT)]],
                    resize_keyboard=True,
                    one_time_keyboard=True,
                ),
                parse_mode=None,
            )
        elif action in {"notify", "card"}:
            await clean_and_clear_pending_actor(callback.from_user.id)
            registry = service_registry()
            service = service_by_id(registry, service_id) if registry else None
            if service is None:
                await _send_dialog(
                    callback.message, "Служение не найдено.", parse_mode=None
                )
            elif action == "card":
                await send_service_card(
                    callback.message, callback.from_user.id, service
                )
            else:
                await ask_for_service_parameters(
                    callback.message,
                    callback.from_user.id,
                    "service_notify",
                    service_id,
                    service_label(service),
                )
        elif action == "tasks":
            pending["step"] = "choose_task"
            pending.pop("active_task", None)
            pending.pop("active_contact_name", None)
            await send_task_choices_page(
                callback.message,
                callback.from_user.id,
                service_id,
                "service_contact",
            )
        elif action == "services":
            await clean_and_clear_pending_actor(callback.from_user.id)
            await request_service_input(
                callback.message,
                "service_contact",
                actor_id=callback.from_user.id,
            )
        await _answer_callback(callback,)

    @admin_router.message(F.users_shared)
    async def on_users_shared(message: Message) -> None:
        if (
            not message.from_user
            or message.chat.type != ChatType.PRIVATE
            or not message.users_shared
        ):
            return
        request_id = message.users_shared.request_id
        request = team_requests.get(message.from_user.id)
        if request and request[0] == request_id:
            team_requests.pop(message.from_user.id)
            await preview_team_binding(message, request)
            return
        pending = pending_shares.get(request_id)
        if pending and pending[0] == message.from_user.id:
            pending_shares.pop(request_id)
        if (
            pending is not None
            and pending[0] == message.from_user.id
            and pending[1] == "service_replace"
            and len(message.users_shared.users) == 1
        ):
            await on_replace_user_shared(message, pending)
            return
        if (
            pending is not None
            and pending[0] == message.from_user.id
            and pending[1] == "plan_user"
            and len(message.users_shared.users) == 1
        ):
            await on_plan_user_shared(message, pending)
            return
        if (
            pending is None
            or pending[0] != message.from_user.id
            or pending[1] not in {"service_admin_add", "service_contact"}
        ):
            await _send_dialog(message, "Выбор пользователя не соответствует активному запросу. "
                "Запустите команду назначения заново.",
                parse_mode=None,
                reply_markup=ReplyKeyboardRemove(),
            )
            return
        if len(message.users_shared.users) != 1:
            await _send_dialog(message, "Нужно выбрать ровно одного пользователя.",
                parse_mode=None,
                reply_markup=ReplyKeyboardRemove(),
            )
            return
        selected_user = message.users_shared.users[0]
        user_id = selected_user.user_id
        operation = pending[1]
        task = pending[3]
        contact_name = pending[4]
        active = pending_inputs.get(message.from_user.id)
        if (
            active is None
            or active.get("operation") != operation
            or active.get("service_id") != pending[2]
            or active.get("step") != "await_user"
            or (
                operation == "service_contact"
                and (
                    active.get("active_task") != task
                    or active.get("active_contact_name") != contact_name
                )
            )
        ):
            await _send_dialog(message, "Выбор пользователя устарел. Выберите задачу и имя заново.",
                parse_mode=None,
                reply_markup=ReplyKeyboardRemove(),
            )
            return
        if operation == "service_contact" and (
            not contact_name
            or (not task and active.get("contact_mode") != "person")
        ):
            await _send_dialog(message, "Не удалось определить задачу. Запустите привязку заново.",
                parse_mode=None,
                reply_markup=ReplyKeyboardRemove(),
            )
            return
        selected_display_name = " ".join(
            part.strip()
            for part in (
                selected_user.first_name or "",
                getattr(selected_user, "last_name", "") or "",
            )
            if part and part.strip()
        )
        await ask_user_assignment_confirmation(
            message,
            message.from_user.id,
            pending[2],
            operation,
            user_id,
            selected_user.username or "",
            task,
            contact_name,
            selected_display_name,
        )

    @admin_router.message(F.chat_shared)
    async def on_chat_shared(message: Message) -> None:
        if (
            not message.from_user
            or message.chat.type != ChatType.PRIVATE
            or not message.chat_shared
        ):
            return
        pending = pending_shares.pop(message.chat_shared.request_id, None)
        if (
            pending is None
            or pending[0] != message.from_user.id
            or pending[1] != "service_chat"
        ):
            await _send_dialog(message, "Выбор чата не соответствует активному запросу. "
                "Запустите /service_chat заново.",
                parse_mode=None,
                reply_markup=ReplyKeyboardRemove(),
            )
            return
        registry = service_registry()
        if registry is None:
            await _send_dialog(message, "Реестр настроек служений недоступен.",
                parse_mode=None,
                reply_markup=ReplyKeyboardRemove(),
            )
            return
        shared_chat = message.chat_shared
        try:
            registry.set_group_chat(
                message.from_user.id,
                pending[2],
                shared_chat.chat_id,
                enabled=True,
            )
        except (PermissionError, ValueError) as exc:
            await _send_dialog(message, _status_text(str(exc), "❌"), parse_mode=None)
            return
        except sqlite3.Error:
            debug.exception("Не удалось сохранить выбранный групповой чат")
            await _send_dialog(message, "Не удалось сохранить групповой чат из-за ошибки базы данных.",
                parse_mode=None,
            )
            return
        if pending[2] == "assembly":
            context.group_chat_id = shared_chat.chat_id
        await clean_and_clear_pending_actor(message.from_user.id)
        title = shared_chat.title or "Групповой чат"
        await _send_dialog(
            message,
            f"✅ Чат сохранён · {title}\n"
            f"📡 ID чата · {ui_code(shared_chat.chat_id)}\n"
            f"🟢 Служение включено\n\n{_service_topic_hint(pending[2])}",
            parse_mode=None,
            reply_markup=ReplyKeyboardRemove(),
        )
        await _send_dialog(
            message,
            "Выберите следующий шаг.",
            reply_markup=service_result_keyboard(
                pending[2], delivery_check=True
            ),
            parse_mode=None,
        )

    def personal_action_button(
        actor_id: int,
        state: dict[str, Any],
        label: str,
        action: str,
        **payload: Any,
    ) -> InlineKeyboardButton:
        token = secrets.token_urlsafe(6)
        pending_personal_actions[token] = (
            actor_id,
            state["session_id"],
            state["screen_id"],
            action,
            payload,
        )
        return InlineKeyboardButton(
            text=label, callback_data=f"pmn:{state['session_id']}:{token}"
        )

    def push_personal_level(
        state: dict[str, Any], level: dict[str, Any]
    ) -> None:
        state["levels"].append({**level, "page": 0})

    def pop_personal_level(state: dict[str, Any]) -> None:
        if len(state["levels"]) > 1:
            state["levels"].pop()

    async def clean_previous_personal_menu(
        state: dict[str, Any]
    ) -> None:
        for token, action in list(pending_personal_actions.items()):
            if action[1] == state.get("session_id"):
                pending_personal_actions.pop(token, None)
        message_id = state.get("menu_message_id")
        chat_id = state.get("menu_chat_id")
        await clean_previous_menu_by_id(
            context.bot, chat_id, message_id, debug
        )

    async def finish_personal_session(actor_id: int) -> None:
        state = pending_inputs.get(actor_id)
        if state and state.get("operation", "").startswith("my_notifications"):
            await clean_previous_personal_menu(state)
        clear_pending_actor(actor_id)

    async def invalidate_personal_session(actor_id: int) -> None:
        state = pending_inputs.get(actor_id)
        if state and state.get("operation", "").startswith("my_notifications"):
            await clean_previous_personal_menu(state)
        clear_pending_actor(actor_id)

    async def current_personal_tasks(
        registry: Any,
        actor_id: int,
        service_id: str,
        state: dict[str, Any],
    ) -> list[str]:
        task_cache = state.setdefault("task_cache", {})
        task_cache_updated = state.setdefault("task_cache_updated", {})
        now = monotonic()
        if (
            service_id not in task_cache
            or now - task_cache_updated.get(service_id, 0)
            >= PERSONAL_TASK_CACHE_TTL_SECONDS
        ):
            loader = getattr(context, "load_service_task_assignments", None)
            if loader is None:
                raise ValueError("Не удалось проверить актуальный график служения.")
            current_assignments = await loader(service_id)
            assigned = set(registry.list_user_tasks(actor_id, service_id))
            task_cache[service_id] = [
                task
                for task, task_info in current_assignments.items()
                if task in assigned and not task_is_informational(task_info)
            ]
            informational_tasks = sorted(
                task
                for task, task_info in current_assignments.items()
                if task_is_informational(task_info)
            )
            if informational_tasks:
                debug.debug(
                    "Информационные задачи исключены из личных уведомлений "
                    "для пользователя %s: %s",
                    actor_id,
                    informational_tasks,
                )
            task_cache_updated[service_id] = monotonic()
        assigned_now = set(registry.list_user_tasks(actor_id, service_id))
        return [task for task in task_cache[service_id] if task in assigned_now]

    async def ensure_default_personal_rule(
        registry: Any, actor_id: int, service_id: str, state: dict[str, Any]
    ) -> str | None:
        """Make sure enabling the service will actually send something.

        Returns the reason it cannot: an enabled rule must cover a task the
        user has in the current schedule. Current tasks without any rule get
        the default rule; disabled rules are left as the user set them.
        """
        rules_by_task = {
            entry["task"]: registry.list_schedules(entry["id"])
            for entry in registry.list_user_texts(actor_id, service_id)
        }
        try:
            tasks = await current_personal_tasks(
                registry, actor_id, service_id, state
            )
        except (OSError, RuntimeError, ValueError):
            # Без графика нельзя проверить, что сохранённые правила
            # относятся к текущим задачам, поэтому включение откладывается.
            debug.exception(
                "Не удалось загрузить задачи для правила по умолчанию"
            )
            return PERSONAL_SCHEDULE_UNAVAILABLE
        if not tasks:
            return PERSONAL_NO_TASKS
        uncovered = [task for task in tasks if not rules_by_task.get(task)]
        if uncovered:
            registry.set_user_service_schedule(
                actor_id, service_id, uncovered, *DEFAULT_PERSONAL_RULE
            )
            return None
        if any(
            rule["enabled"]
            for task in tasks
            for rule in rules_by_task[task]
        ):
            return None
        return PERSONAL_RULES_DISABLED

    def personal_rule_label(rule: dict) -> str:
        return (
            f"{'🟢' if rule['enabled'] else '⚪'} "
            f"{'✏️' if rule['origin'] == 'user' else '👤'} {rule['task'][:24]} · "
            f"{_rule_label(rule['reminder_days'], rule['reminder_time'])}"
        )

    def personal_rule(
        registry: Any, actor_id: int, service_id: str, schedule_id: int
    ) -> dict:
        """Напоминание человека в служении; чужое — как отсутствующее."""
        rule = next(
            (
                item
                for item in registry.list_user_service_schedules(
                    actor_id, service_id
                )
                if item["id"] == schedule_id
            ),
            None,
        )
        if rule is None:
            raise ValueError("Напоминание больше не существует.")
        return rule

    def shortened_user_body(body: str | None) -> str | None:
        """Прежние тексты могли быть длиннее нынешнего лимита: копия
        берёт самое длинное начало в пределах лимита, а если обрезка
        задела поле шаблона «{…}», отрезает только его."""
        if not body or len(body.encode("utf-16-le")) // 2 <= USER_REMINDER_BODY_LIMIT:
            return body
        units = 0
        for index, character in enumerate(body):
            units += len(character.encode("utf-16-le")) // 2
            if units > USER_REMINDER_BODY_LIMIT:
                body = body[:index]
                break
        while body:
            try:
                validate_notification_template(
                    body, PERSONAL_TEMPLATE_FIELDS, "Текст личного напоминания"
                )
                return body.rstrip() or None
            except ValueError:
                cut = max(body.rfind("{"), body.rfind("}"))
                body = body[:cut] if cut >= 0 else ""
        return None

    async def add_own_personal_rule(
        registry: Any, actor_id: int, service_id: str, task: str,
        days: int, reminder_time: str, state: dict[str, Any],
    ) -> dict:
        if task not in await current_personal_tasks(
            registry, actor_id, service_id, state
        ):
            raise ValueError("Вы больше не привязаны к этой задаче.")
        text_id = registry.ensure_user_text(actor_id, service_id, task)
        return registry.add_schedule(
            text_id, days, reminder_time, origin="user"
        )

    async def render_current_personal_level(
        target: Message,
        actor_id: int,
        state: dict[str, Any],
        *,
        clean_previous: bool = True,
    ) -> None:
        registry = service_registry()
        if registry is None:
            await _send_dialog(
                target,
                "Реестр настроек служений недоступен. Попробуйте позже.",
                parse_mode=None,
            )
            return
        if clean_previous:
            await clean_previous_personal_menu(state)
        state["screen_id"] = secrets.token_urlsafe(8)

        level = state["levels"][-1]
        name = level["name"]
        # items листаются по страницам; actions и navigation видны всегда.
        items: list[list[InlineKeyboardButton]] = []
        actions: list[InlineKeyboardButton] = []
        navigation: list[InlineKeyboardButton] = []
        if name == "summary":
            summary = registry.get_user_notifications_state(actor_id)
            services = summary["per_service"]
            lines = [
                "🔔 Мои личные уведомления",
                f"Включено: {summary['enabled_count']} · "
                f"выключено: {summary['disabled_count']}",
                "",
                "Выберите служение или измените все настройки:",
            ]
            for item in services:
                service = service_by_id(registry, item["service_id"])
                label = service_label(service) if service else item["service_id"]
                items.append([
                    personal_action_button(
                        actor_id,
                        state,
                        f"{'🟢' if item['enabled'] else '⚪'} {label}",
                        "open_service",
                        service_id=item["service_id"],
                    )
                ])
            month = registry.get_month_summary(actor_id)
            items.append([
                personal_action_button(
                    actor_id, state,
                    "📆 Сводка на месяц: " + (
                        f"🟢 {month_summary_label(month)}"
                        if month["enabled"] else "⚪ выключена"
                    ),
                    "open_month",
                )
            ])
            text = "\n".join(lines)
            if not services:
                text = (
                    "ℹ️ Вы пока не привязаны ни к одной задаче. "
                    "Обратитесь к администратору служения."
                )
            if services:
                actions.extend(
                    [
                        personal_action_button(
                            actor_id, state, "✅ Включить все", "bulk",
                            enabled=True,
                        ),
                        personal_action_button(
                            actor_id, state, "🔕 Выключить все", "bulk",
                            enabled=False,
                        ),
                    ]
                )
                navigation.append(
                    personal_action_button(
                        actor_id, state, "✖️ Закрыть", "finish"
                    )
                )
        elif name == "service":
            service_id = level["service_id"]
            if service_id not in registry.list_user_services(actor_id):
                raise ValueError("Вы больше не привязаны к этому служению.")
            service = service_by_id(registry, service_id)
            if service is None:
                raise ValueError("Служение не найдено.")
            enabled = registry.get_user_notifications_enabled(
                actor_id, service_id
            )
            tasks = sort_tasks_for_display(
                await current_personal_tasks(registry, actor_id, service_id, state),
                service_id,
            )
            rules = sort_tasks_for_display(
                registry.list_user_service_schedules(actor_id, service_id),
                service_id, name=lambda rule: rule["task"],
            )
            text = (
                f"🔔 {service_label(service)}\n\n"
                f"Личные уведомления: "
                f"{'🟢 включены' if enabled else '⚪ выключены'}\n"
                f"📝 Ваши задачи: {', '.join(tasks) if tasks else 'нет'}\n"
                f"⏰ Напоминаний: {len(rules)} (своих — до {USER_REMINDERS_PER_SERVICE})\n\n"
                "👤 — от админа: можно только включить или выключить "
                "(или скопировать как своё). ✏️ — ваши: своё время и текст."
            )
            for rule in rules:
                items.append([
                    personal_action_button(
                        actor_id, state, personal_rule_label(rule),
                        "open_rule", service_id=service_id,
                        schedule_id=rule["id"],
                    )
                ])
            actions = [
                personal_action_button(
                    actor_id, state,
                    "🔕 Выключить все" if enabled else "🔔 Включить",
                    "toggle_service", service_id=service_id,
                ),
            ]
            own_count = sum(rule["origin"] == "user" for rule in rules)
            if tasks and own_count < USER_REMINDERS_PER_SERVICE:
                actions.append(
                    personal_action_button(
                        actor_id, state, "➕ Своё напоминание", "add_rule",
                        service_id=service_id,
                    )
                )
            navigation = [
                personal_action_button(
                    actor_id, state, "⬅️ К служениям", "back"
                ),
            ]
        elif name in {"rule", "delete_rule"}:
            service_id = level["service_id"]
            rule = personal_rule(registry, actor_id, service_id, level["schedule_id"])
            service = service_by_id(registry, service_id)
            own = rule["origin"] == "user"
            if name == "delete_rule":
                text = (
                    f"Удалить напоминание «{rule['task']}» · "
                    f"{_rule_label(rule['reminder_days'], rule['reminder_time'])}?"
                )
                actions = [
                    personal_action_button(
                        actor_id, state, "🗑 Да, удалить", "confirm_delete_rule",
                        service_id=service_id, schedule_id=rule["id"],
                    ),
                ]
                navigation = [
                    personal_action_button(actor_id, state, "⬅️ Отмена", "back"),
                ]
            else:
                admin_text = (
                    (service or {}).get("personal_templates", {}).get(rule["task"])
                    or "стандартный текст бота"
                )
                body = rule["body"] or admin_text
                if len(body) > 300:
                    # Карточка — одно сообщение; полный текст придёт в
                    # самом напоминании.
                    body = body[:300].rstrip() + "…"
                header = personal_reminder_header(
                    (service or {}).get("name", service_id), rule["task"],
                    "дата служения", registry.list_service_tasks(service_id),
                )
                text = (
                    f"{'✏️ Своё' if own else '👤 От админа'} напоминание · "
                    f"{rule['task']}\n"
                    f"⏰ {_rule_label(rule['reminder_days'], rule['reminder_time'])}"
                    f" · {'🟢 включено' if rule['enabled'] else '⚪ выключено'}\n\n"
                    f"Заголовок: {header}\n"
                    f"Текст: {body}"
                )
                if not registry.get_user_notifications_enabled(
                    actor_id, service_id
                ):
                    text += (
                        "\n\n⚠️ Личные уведомления служения выключены — "
                        "напоминания не придут. Включите их на экране служения."
                    )
                if not own:
                    text += (
                        "\n\nℹ️ Напоминание настроил админ — его можно только "
                        "включить или выключить. Чтобы изменить время или "
                        "текст, скопируйте его как своё."
                    )
                actions = [
                    personal_action_button(
                        actor_id, state,
                        "🔕 Выключить" if rule["enabled"] else "🔔 Включить",
                        "toggle_rule", service_id=service_id,
                        schedule_id=rule["id"],
                    ),
                ]
                if own:
                    actions.extend([
                        personal_action_button(
                            actor_id, state, "⏰ Изменить время", "rule_time",
                            service_id=service_id, schedule_id=rule["id"],
                        ),
                        personal_action_button(
                            actor_id, state, "✏️ Изменить текст", "rule_text",
                            service_id=service_id, schedule_id=rule["id"],
                        ),
                    ])
                    if rule["body"]:
                        actions.append(
                            personal_action_button(
                                actor_id, state, "🔄 Текст админа",
                                "reset_rule_text", service_id=service_id,
                                schedule_id=rule["id"],
                            )
                        )
                if sum(
                    item["origin"] == "user"
                    for item in registry.list_user_service_schedules(
                        actor_id, service_id
                    )
                ) < USER_REMINDERS_PER_SERVICE:
                    actions.append(
                        personal_action_button(
                            actor_id, state, "📋 Копировать как своё",
                            "copy_rule", service_id=service_id,
                            schedule_id=rule["id"],
                        )
                    )
                if own:
                    actions.append(
                        personal_action_button(
                            actor_id, state, "🗑 Удалить", "delete_rule",
                            service_id=service_id, schedule_id=rule["id"],
                        )
                    )
                navigation.append(
                    personal_action_button(actor_id, state, "⬅️ Назад", "back")
                )
        elif name == "add_task":
            service_id = level["service_id"]
            tasks = sort_tasks_for_display(
                await current_personal_tasks(registry, actor_id, service_id, state),
                service_id,
            )
            text = "➕ Своё напоминание\nℹ️ Выберите задачу, о которой напомнить."
            for task in tasks:
                items.append([
                    personal_action_button(
                        actor_id, state, f"{task_emoji(task)} {task}",
                        "add_task_pick", service_id=service_id, task=task,
                    )
                ])
            navigation.append(
                personal_action_button(actor_id, state, "⬅️ Назад", "back")
            )
        elif name == "month":
            month = registry.get_month_summary(actor_id)
            text = (
                "📆 Сводка на месяц\n\n"
                f"Статус: {'🟢 включена' if month['enabled'] else '⚪ выключена'}\n"
                f"⏰ Когда: {month_summary_label(month)}\n\n"
                "ℹ️ Один раз в месяц, перед первым воскресеньем, бот пришлёт "
                "все ваши служения на этот месяц. Посмотреть сразу — "
                "«📆 На месяц» в /start или /my_schedule."
            )
            for days, reminder_time in PERSONAL_RULE_PRESETS:
                current = (days, reminder_time) == (
                    month["reminder_days"], month["reminder_time"]
                )
                items.append([
                    personal_action_button(
                        actor_id, state,
                        f"{'✅' if current else '⏰'} "
                        f"{month_summary_label({'reminder_days': days, 'reminder_time': reminder_time})}",
                        "month_time_pick", days=days, reminder_time=reminder_time,
                    )
                ])
            actions = [
                personal_action_button(
                    actor_id, state,
                    "🔕 Выключить" if month["enabled"] else "🔔 Включить",
                    "toggle_month",
                ),
                personal_action_button(
                    actor_id, state, "✏️ Ввести вручную", "month_time_input"
                ),
            ]
            navigation.append(
                personal_action_button(actor_id, state, "⬅️ Назад", "back")
            )
        elif name == "add_time":
            service_id, task = level["service_id"], level["task"]
            text = (
                f"➕ Своё напоминание · {task}\n"
                "ℹ️ Когда напомнить? Свой текст можно задать на следующем "
                "шаге; без него придёт текст админа."
            )
            for days, reminder_time in PERSONAL_RULE_PRESETS:
                items.append([
                    personal_action_button(
                        actor_id, state, f"⏰ {_rule_label(days, reminder_time)}",
                        "add_time_pick", service_id=service_id, task=task,
                        days=days, reminder_time=reminder_time,
                    )
                ])
            actions.append(
                personal_action_button(
                    actor_id, state, "✏️ Ввести вручную", "add_time_input",
                    service_id=service_id, task=task,
                )
            )
            navigation.append(
                personal_action_button(actor_id, state, "⬅️ Назад", "back")
            )
        else:
            raise ValueError("Экран личных уведомлений устарел.")

        pages = _personal_item_pages(items)
        page = min(max(level.get("page", 0), 0), len(pages) - 1)
        level["page"] = page
        rows = [list(group) for group in pages[page]]
        rows.extend(layout_buttons(actions))
        page_navigation = [
            personal_action_button(
                actor_id, state, label, "page", page=next_page
            )
            for next_page, label in (
                (page - 1, f"⬅️ Стр. {page}"),
                (page + 1, f"➡️ Стр. {page + 2}"),
            )
            if 0 <= next_page < len(pages)
        ]
        if page_navigation:
            rows.append(page_navigation)
        if navigation:
            rows.append(navigation)
        if len(pages) > 1:
            text = f"{text}\n📊 Страница {page + 1}/{len(pages)}"
        sent = await _send_dialog(
            target,
            text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            clean_previous=False,
            _dialog_keep_rows=True,
            _dialog_keyboard_limit=sum(len(row) for row in rows),
        )
        if sent is not None:
            state["menu_message_id"] = sent.message_id
            state["menu_chat_id"] = target.chat.id

    def upcoming_text(registry: Any, actor_id: int, events: list) -> str:
        lines = [f"📅 Мои служения · ближайшие {UPCOMING_WEEKS} недель", ""]
        body = personal_schedule_lines(
            events, linked_assignments(registry, actor_id),
            service_labels(registry),
        )
        lines.extend(body or [
            f"ℹ️ В ближайшие {UPCOMING_WEEKS} недель назначений в графике нет."
        ])
        return "\n".join(lines)

    async def open_my_month(
        message: Message, actor_id: int, year: int | None = None,
        month: int | None = None,
    ) -> None:
        """«📆 На месяц» (этап 4.1): назначения человека за месяц."""
        registry = service_registry()
        loader = getattr(context, "load_upcoming_service_events", None)
        today = datetime.now(context.timezone).date()
        current = (today.year, today.month)
        following = next_month(*current)
        year, month = (year, month) if year else current
        other, arrow = (
            (following, "➡️") if (year, month) == current else (current, "⬅️")
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=f"{arrow} {month_title(*other).capitalize()}",
                callback_data=f"mymonth:{other[0]:04d}{other[1]:02d}",
            )],
            [InlineKeyboardButton(
                text=start_menu_items["my_schedule"],
                callback_data="menu:my_schedule",
            )],
            [InlineKeyboardButton(
                text=start_menu_items["start"], callback_data="menu:start",
            )],
        ])
        if registry is None or loader is None:
            await _send_dialog(
                message, "⚠️ График сейчас недоступен. Попробуйте позже.",
                parse_mode=None,
            )
            return
        try:
            linked = linked_assignments(registry, actor_id)
            if not linked:
                await _send_dialog(
                    message,
                    "ℹ️ Вы пока не привязаны ни к одной задаче. "
                    "Обратитесь к администратору служения.",
                    parse_mode=None,
                )
                return
            events = await loader(
                since=date(year, month, 1), until=month_end(year, month),
                approved_only=True,
            )
            text = month_summary_text(
                events, linked, service_labels(registry), year, month
            )
        except sqlite3.Error:
            debug.exception("Не удалось прочитать назначения пользователя")
            text = "❌ Не удалось прочитать ваши назначения. Попробуйте позже."
        except (OSError, RuntimeError, ValueError):
            debug.exception("Не удалось загрузить график для «На месяц»")
            text = "⚠️ Не удалось загрузить график. Попробуйте позже."
        await _send_dialog(message, text, reply_markup=keyboard)

    @admin_router.callback_query(F.data.startswith("mymonth:"))
    async def on_my_month(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback)
            return
        raw = callback.data.partition(":")[2]
        today = datetime.now(context.timezone).date()
        allowed = {
            (today.year, today.month), next_month(today.year, today.month)
        }
        try:
            year, month = int(raw[:4]), int(raw[4:])
        except ValueError:
            year = month = 0
        if len(raw) != 6 or (year, month) not in allowed:
            await _answer_callback(callback, "⚠️ Экран устарел. Откройте /my_schedule.")
            return
        await _answer_callback(callback)
        await open_my_month(callback.message, callback.from_user.id, year, month)

    async def open_my_schedule(message: Message, actor_id: int) -> None:
        registry = service_registry()
        loader = getattr(context, "load_upcoming_service_events", None)
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=start_menu_items["my_month"],
                        callback_data="menu:my_month",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=start_menu_items["my_notifications"],
                        callback_data="menu:my_notifications",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=start_menu_items["start"],
                        callback_data="menu:start",
                    )
                ],
            ]
        )
        if registry is None or loader is None:
            await _send_dialog(
                message, "⚠️ График сейчас недоступен. Попробуйте позже.",
                parse_mode=None,
            )
            return
        try:
            if not registry.list_user_services(actor_id):
                await _send_dialog(
                    message,
                    "ℹ️ Вы пока не привязаны ни к одной задаче. "
                    "Обратитесь к администратору служения.",
                    parse_mode=None,
                )
                return
            text = upcoming_text(
                registry, actor_id, await loader(approved_only=True)
            )
        except sqlite3.Error:
            debug.exception("Не удалось прочитать назначения пользователя")
            text = "❌ Не удалось прочитать ваши назначения. Попробуйте позже."
        except (OSError, RuntimeError, ValueError):
            debug.exception("Не удалось загрузить график для «Мои служения»")
            text = "⚠️ Не удалось загрузить график. Попробуйте позже."
        await _send_dialog(message, text, reply_markup=keyboard)

    # --- Замена ответственного (этап 3.3) ---

    async def start_replacement(
        service_id: str, event_date, task: str, name: str,
        telegram_id: int | None = None,
    ) -> None:
        registry = service_registry()
        if registry is None:
            return
        await start_replacement_search(
            context.bot, registry, service_id, event_date, task, name,
            telegram_id, admin_actor_id=context.admin_id,
            tz=context.timezone, logger=debug,
            schedule_close=getattr(context, "schedule_replacement_close", None),
            notify_group=False,
        )

    async def close_replacement_poll(
        poll_id: str, substitute: dict | None = None,
        actor_id: int | None = None,
        *, expected_together: dict | None = None, expected_approvals: dict | None = None,
        old_telegram_id=NO_REPLACEMENT_PREVIEW,
    ) -> bool:
        """Итог опроса по сроку (substitute=None) или замена по /change
        (в том числе для запроса без опроса или с закрытым опросом)."""
        registry = service_registry()
        poll = registry.get_replacement_poll(poll_id) if registry else None
        if poll is None:
            return False
        closed = await finish_replacement(
            context.bot, registry, poll, substitute,
            source="admin" if substitute else "poll", actor_id=actor_id,
            admin_actor_id=context.admin_id, tz=context.timezone,
            logger=debug, report_limit=TELEGRAM_TEXT_LIMIT,
            old_telegram_id=old_telegram_id, expected_approvals=expected_approvals,
            **({"expected_together": expected_together} if expected_together is not None else {}),
        )
        cancel = getattr(context, "cancel_replacement_close", None)
        if closed and substitute is not None and callable(cancel):
            cancel(poll_id)
        return closed

    if not callable(getattr(context, "on_assignment_declined", None)):
        context.on_assignment_declined = start_replacement
    context.close_replacement_poll = close_replacement_poll

    @router.poll_answer()
    async def on_replacement_poll_answer(poll_answer) -> None:
        user = getattr(poll_answer, "user", None)
        registry = service_registry()
        if user is None or registry is None or user.is_bot:
            return
        full_name = " ".join(
            part for part in (user.first_name, user.last_name) if part
        )
        try:
            run = registry.get_readiness_run_by_poll(poll_answer.poll_id)
            if run is None and registry.get_replacement_poll(
                poll_answer.poll_id
            ) is None:
                # Опрос готовности только что отправлен и ещё не записан —
                # ответ учтётся сразу после записи.
                if readiness.hold_early_answer(
                    poll_answer.poll_id, user.id, user.username or "",
                    full_name, list(poll_answer.option_ids or ()),
                ):
                    return
            if run is not None:
                # Опрос готовности (этап 5): варианты — даты месяца.
                registry.record_readiness_answer(
                    poll_answer.poll_id, user.id, user.username or "",
                    full_name,
                    readiness.answer_dates(
                        poll_answer.option_ids,
                        run.get("options") or run["dates"],
                        reverse_poll=run.get("reverse_poll", False),
                        all_dates_option=run.get("all_dates_option"),
                    ),
                )
                return
        except (ValueError, sqlite3.Error):
            debug.exception("Не удалось сохранить ответ в опросе готовности")
            return
        try:
            registry.record_poll_answer(
                poll_answer.poll_id, user.id, user.username or "", full_name,
                poll_answer_choice(poll_answer.option_ids),
            )
        except (ValueError, sqlite3.Error):
            debug.exception("Не удалось сохранить ответ в опросе замены")

    def service_admins_text(registry, service_id: str) -> str:
        people = []
        for admin in registry.list_service_admin_details(service_id):
            person = registry.service_person(service_id, admin["telegram_id"])
            name = person["name"] if person else None
            username = admin["username"] or (person or {}).get("username")
            label = " / ".join(
                part for part in (name, f"@{username}" if username else None)
                if part
            )
            people.append(label or "админ без имени")
        return ", ".join(people) or "админы не назначены — обратитесь к суперадмину"

    async def admin_assign_replacement(
        actor_id: int, service_id: str, event_date, task: str,
        old_name: str, substitute: dict,
        *, expected_together: dict | None = None, expected_approvals: dict | None = None,
        old_telegram_id=NO_REPLACEMENT_PREVIEW,
        request_id: str | None = None,
    ) -> bool:
        """Замена от админа — без отказа участника. Если по этому человеку
        уже есть запрос (опрос), он закрывается этой заменой."""
        registry = service_registry()
        request = registry.find_active_replacement_request(
            service_id, event_date.isoformat(), task, old_name, poll_id=request_id,
        )
        if request_id is not None and request is None:
            # The selected request disappeared while the bot checked the schedule.
            # Do not silently turn a reply into a new assignment by name.
            return False
        if request is not None:
            return await close_replacement_poll(
                request["poll_id"], substitute, actor_id, expected_together=expected_together,
                old_telegram_id=old_telegram_id, expected_approvals=expected_approvals,
            )
        service = registry.get_service(service_id)
        if service is None:
            return False
        if not await assign_replacement(
            context.bot, registry, service, event_date, task, old_name,
            substitute, source="admin", actor_id=actor_id,
            admin_actor_id=context.admin_id, logger=debug,
            report_limit=TELEGRAM_TEXT_LIMIT, expect_current=True,
            expected_together=expected_together, old_telegram_id=old_telegram_id,
            expected_approvals=expected_approvals,
        ):
            return False
        interaction.info(
            "Замена назначена админом: service=%s task=%s date=%s actor=%s",
            service_id, task, event_date, actor_id,
        )
        return True

    def substitute_by_username(
        registry, service_id: str, task: str, username: str
    ) -> dict | None:
        person = registry.find_service_person_by_username(service_id, username)
        if person is None or not person.get("telegram_id"):
            return None
        named = registry.service_person(
            service_id, person["telegram_id"], task
        ) or person
        return {
            "name": named["name"],
            "telegram_id": person["telegram_id"],
            "username": named.get("username") or person.get("username") or "",
        }

    # --- Экран «📅 График» → «🔁 Замены» (этап 3.4) ---

    def replace_button(text: str, pending: dict, action: str, arg="") -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=text,
            callback_data=f"rpl:{pending['session_id']}:{action}:{arg}",
        )

    def replace_window_end():
        """Последний день следующего месяца."""
        today = datetime.now(context.timezone).date()
        next_month = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
        return (next_month + timedelta(days=32)).replace(day=1) - timedelta(days=1)

    def replace_events_window(events: list, service_id: str, end=None) -> list:
        """События служения с сегодня: текущий и следующий месяц."""
        today = datetime.now(context.timezone).date()
        last = end or replace_window_end()
        return [
            event for event in events
            if event.service_id == service_id
            and today <= event.event_date <= last
            and any(
                item.name and not item.is_informational
                for item in event.assignments
            )
        ]

    def replace_weeks(events: list, service_id: str, range_cache: dict, hidden: set[str], sources) -> list[dict]:
        registry = service_registry()
        own = {task["name"]: task["day"] for task in registry.plan_tasks(service_id)
               if task.get("day") is not None}

        def range_roles(sunday):
            if sunday not in range_cache:
                snapshot = schedule_plan.approved_range_week(registry, service_id, sunday)
                mapped = {}
                if snapshot:
                    window, task, _ = snapshot
                    interval = tuple(sunday + timedelta(days=n) for n in window)
                    roles = schedule_plan.range_assignment_roles(registry, service_id, sunday, snapshot)
                    for (moment, name), flags in roles.items():
                        mapped[moment, task, name] = {
                            (moment, moment) if fixed else interval for fixed in flags
                        }
                range_cache[sunday] = mapped
            return range_cache[sunday]

        weeks = {}
        for group in schedule_plan.week_events(events, own):
            day = group["date"]
            anchor = day + timedelta(days=(6 - day.weekday()) % 7)
            for item, moment in zip(group["assignments"], group["moments"]):
                if item.is_informational or not item.name or normalized_name(item.task) in hidden:
                    continue
                key = (moment, item.task, item.name)
                origins = sources.get(key)
                sundays = sorted(map(date.fromisoformat, origins)) if origins else [anchor]
                for sunday in sundays:
                    spans = range_roles(sunday).get(key)
                    if not origins and spans is None and moment.weekday() != 6:
                        # Окно после воскресенья попадает в следующую календарную неделю.
                        previous = moment - timedelta(days=moment.weekday() + 1)
                        spans = range_roles(previous).get(key)
                        if spans:
                            sunday = previous
                    block = weeks.setdefault(sunday, {
                        "date": sunday, "assignments": [], "moments": [], "spans": {},
                    })
                    if origins and key in block["spans"]:
                        continue
                    block["assignments"].append(item)
                    block["moments"].append(moment)
                    block["spans"][key] = spans or {(moment, moment)}
        for sunday, block in weeks.items():
            spans = set().union(*block["spans"].values())
            block["kind"], block["title"] = schedule_plan.period_label(sunday, spans)
        return [weeks[sunday] for sunday in sorted(weeks)]

    def replace_period(block, day, task, names):
        spans = set().union(*(block["spans"][day, task, name] for name in names))
        labels = [
            f"{_WEEKDAYS[start.weekday()]} {start:%d.%m}" if start == end
            else f"{start:%d.%m}–{end:%d.%m}"
            for start, end in sorted(spans)
        ]
        return " / ".join(labels)

    def replace_path(pending):
        return (
            f"🔁 {pending['label']} › График › Замены › {pending['week']['title']}"
            f" › {pending['task']}"
        )

    def selected_replace_period(pending):
        names = [pending["old_name"]] if pending.get("old_name") else pending["task_people"]
        return replace_period(pending["week"], pending["event"].event_date, pending["task"], names)

    def week_items(block: dict, service_id: str) -> list[tuple]:
        """Задачи недели по порядку дней: (день, задача, люди)."""
        items: dict[tuple, list[str]] = {}
        for item, moment in zip(block["assignments"], block["moments"]):
            if item.is_informational or not item.name:
                continue
            names = items.setdefault((moment, item.task), [])
            if item.name not in names:
                names.append(item.name)
        ordered = sort_tasks_for_display(
            items.items(), service_id, name=lambda entry: entry[0][1],
        )
        return [
            (day, task, names)
            for (day, task), names in sorted(
                ordered, key=lambda entry: entry[0][0]
            )
        ]

    def replace_day_groups(block, service_id, plan, window):
        # A fixed and a flexible assignment may start on the same day. Keep
        # their actual periods separate without changing the action indices.
        groups = {}
        for day, task, names in week_items(block, service_id):
            for name in names:
                for span in block["spans"][day, task, name]:
                    groups.setdefault(span, {}).setdefault(task, []).append((day, name))
        sunday = block["date"]
        slots = (plan.get("approved") or {}).get(sunday.isoformat())
        if slots is not None:
            for role in plan.get("approved_tasks") or ():
                task = role["name"]
                if slots.get(task) or any(task in tasks for tasks in groups.values()):
                    continue
                offset = role.get("day")
                if offset is None and not role.get("window"):
                    offset = role.get("default_day")
                days = (offset, offset) if offset is not None else (role.get("window") or window)
                span = tuple(sunday + timedelta(days=n) for n in days)
                groups.setdefault(span, {})[task] = []
        return groups

    def replace_approved_details(registry, service_id, weeks, plan, approvals, notes):
        """Resolve contacts and source Sundays from the same approved snapshots."""
        dates = {day for week in weeks.values() for day in week["moments"]}
        # A task may belong to a Sunday in the neighboring month.
        months = {(day + timedelta(days=n)).strftime("%Y-%m") for day in dates for n in (-6, 0, 6)}
        people = None
        contacts = {}
        sources = {}
        for month in months:
            snapshot = plan if plan and plan["month"] == month else registry.get_schedule_plan(service_id, month)
            if month in approvals and approvals[month] != (snapshot or {}).get("approved_at"):
                # The displayed names are from the previously loaded events.
                # A newer approval may give the same name to another account.
                return None, {}
            if not snapshot or snapshot.get("approved") is None:
                continue
            if people is None:
                people = registry.readiness_people(service_id)
            if notes:
                # A personal shift can put the assignment under the next calendar
                # Sunday in the picker. Its notes belong to the approved Sunday.
                for source, slots in snapshot["approved"].items():
                    week = {**snapshot, "approved": {source: slots}}
                    for event in schedule_plan.plan_events(week, people):
                        for item in event.assignments:
                            sources.setdefault((event.event_date, item.task, item.name), set()).add(source)
            # As in the monthly overview, the last published approval can
            # still identify a former one-off after they qualified and left.
            snapshot = {**snapshot, "approved_one_off": schedule_plan._telegram_identities(snapshot, people)}
            for day, task, assigned in schedule_plan._overview_assignments(registry, snapshot, people, False, {}):
                if day not in dates:
                    continue
                for key, person in assigned.items():
                    name = person["name"] if person else schedule_plan.assignment_name(key)
                    identity = (day, task, name)
                    contact = person if person and person.get("in_roster") else {}
                    if contacts.setdefault(identity, contact) != contact:
                        # The action list combines simultaneous namesakes.
                        contacts[identity] = {}
        if notes:
            # A substitute may already be assigned on this date for another
            # week. The merged row needs both Sundays even if the name is known.
            for moment in dates:
                for row in registry.list_replacements(service_id, moment.isoformat(), include_source=True):
                    if row["source_sunday"]:
                        old = (moment, row["task"], row["old_name"])
                        sources.get(old, set()).discard(row["source_sunday"])
                        key = (moment, row["task"], row["new_name"])
                        sources.setdefault(key, set()).add(row["source_sunday"])
        return contacts, sources

    def replace_month_text(pending: dict) -> str:
        """Текущий график месяца выбранной недели (решение 17, 5в): все
        задачи и назначения с заменами, выбранная неделя — ▶️."""
        registry = service_registry()
        sunday = pending["week"]["date"]
        service_id = pending["service_id"]
        month = f"{sunday:%Y-%m}"
        plan = registry.get_schedule_plan(service_id, month)
        source = (
            "утверждённый" if plan is not None and plan["approved"] is not None
            else "из Excel"
        )
        lines = [
            f"📋 График на {month_title(sunday.year, sunday.month)} "
            f"({source}, с заменами):"
        ]
        shown = schedule_plan.visible_schedule(registry, plan or {"service_id": service_id})
        if shown.get("approved_at") != pending["approvals"].get(month):
            # The buttons still describe the previously loaded events.
            shown = {"schedule_labels": shown["schedule_labels"]}
        options = schedule_display_options(registry, service_id)
        contacts = unambiguous_contacts(
            registry.list_responsible_contacts(pending["actor_id"], service_id)
        )
        short_names = registry.service_display_names(service_id)
        by_date = {}
        weeks = {
            block["date"]: block for block in pending.get("month_weeks") or pending["weeks"]
            if block["date"].strftime("%Y-%m") == month
        }
        notes = shown.get("schedule_notes")
        approved, sources = replace_approved_details(registry, service_id, weeks, plan, pending["approvals"], notes)

        def label(task, assignment):
            day, name = assignment
            if approved is None:
                return name
            person = approved.get((day, task, name))
            if person is not None:
                return user_link(person.get("telegram_id"), display_name(person, name))
            if day not in by_date:
                current = contacts | registry.one_off_contacts(service_id, day)
                for row in registry.list_replacements(service_id, day.isoformat()):
                    key = row["task"], row["new_name"]
                    if not row["telegram_id"] or current.get(key, {}).get("telegram_id") != row["telegram_id"]:
                        # A guest may share a short name with a member of another duty.
                        current[key] = {}
                by_date[day] = current
            if by_date[day].get((task, name)) == {}:
                return name
            return assignment_person_label(task, name, by_date[day], display_names=short_names)

        # Empty weeks belong in the overview but have no replacement actions.
        for day, slots in (shown.get("approved") or {}).items():
            if not any(slots.values()):
                anchor = date.fromisoformat(day)
                weeks.setdefault(anchor, {"date": anchor, "assignments": [], "moments": []})
        roles = shown.get("approved_tasks") or []
        flexible = len(roles) == 1 and "window" in roles[0]
        grouped = [
            (block, replace_day_groups(block, service_id, shown, options["window"]))
            for _, block in sorted(weeks.items())
        ]
        displayed = {start.isoformat() for _, groups in grouped for start, _ in groups}
        emitted = set()
        for block, groups in grouped:
            mark = "▶️" if block["date"] == sunday else "🗓"
            weekly = len(groups) > 1 and service_id != "office_cleaning"
            if weekly:
                title = schedule_plan.schedule_week_label(block["date"], max(end for _, end in groups))
                lines += ["", f"{mark} {title}"]
            for (start, end), tasks in sorted(groups.items()):
                if not weekly:
                    lines.append("")
                lines.extend(schedule_plan.actual_date_lines(
                    service_id, start, end, schedule_plan.tasks_in_plan_order(tasks, roles), label,
                    labels=shown["schedule_labels"],
                    sunday_only=not weekly, empty=options["empty"], marker=None if weekly else mark,
                    flexible=flexible,
                ))
                if notes:
                    source = block["date"].isoformat()
                    origins = set()
                    for task, assignments in tasks.items():
                        if not assignments:
                            origins.add(source)
                        for moment, name in assignments:
                            origins.add(moment.isoformat())
                            origins.update(sources.get((moment, task, name), (source,)))
                    # Preserve a date's own heading when another group also refers to it.
                    extra = (origins & notes.keys()) - displayed - emitted
                    lines.extend(schedule_plan._note_lines(
                        notes, start.isoformat(), *extra, emitted=emitted,
                    ))
        return "\n".join(lines)

    def replace_bottom(pending: dict, back: str = "week") -> list:
        """Нижний ряд экранов замены: к неделе (к неделям) и к графику."""
        kind = pending["week"]["kind"]
        label = {"date": "К дате", "range": "К периоду", "week": "К неделе"}[kind]
        if back != "week":
            kinds = {block["kind"] for block in pending["weeks"]}
            label = "К датам" if kinds == {"date"} else "К неделям" if kinds == {"week"} else "К периодам"
        return [
            replace_button(
                f"⬅️ {label}",
                pending, "weekback" if back == "week" else "dates",
            ),
            replace_button("📅 К графику", pending, "graph"),
        ]

    async def send_replace_screen(message: Message, text: str,
                                  rows: list, *, paged: bool = False) -> None:
        """paged — длинный список (заменяющие): листание по страницам,
        «⬅️ К …» и «📅 К графику» на каждой странице внизу."""
        await _send_dialog(
            message, text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            _dialog_keep_rows=not paged,
            _dialog_keyboard_limit=(
                12 if paged else sum(len(row) for row in rows)
            ),
            _dialog_text_limit=TELEGRAM_TEXT_LIMIT,
            parse_mode=None,
        )

    def replacement_approvals(registry, service_id, events):
        months = {f"{event.event_date + timedelta(days=n):%Y-%m}" for event in events for n in (-6, 0, 6)}
        return {month: (registry.get_schedule_plan(service_id, month) or {}).get("approved_at")
                for month in months}

    async def open_replace_dates(
        message: Message, actor_id: int, service_id: str, notice: str = "",
        week: date | None = None, *, month: date | None = None,
    ) -> None:
        """«📅 График» → «🔁 Замены»: недели текущего и следующего месяца
        (решение 17, 5в). week — сразу открыть неделю (после замены)."""
        registry = service_registry()
        service = service_by_id(registry, service_id) if registry else None
        loader = getattr(context, "load_upcoming_service_events", None)
        if service is None or loader is None:
            await _send_dialog(message, "Замена сейчас недоступна.", parse_mode=None)
            return
        await clean_and_clear_pending_actor(actor_id)
        today = datetime.now(context.timezone).date()
        try:
            # С начала месяца — для графика над кнопками (прошедшие недели
            # и задачи месяца тоже); кнопки замены — только с сегодня.
            # Понедельник недели 1-го числа: первая неделя месяца целиком.
            month_start = (month or today).replace(day=1)
            end = (date(*next_month(month.year, month.month), 1) + timedelta(days=5)
                   if month else replace_window_end())
            month_start -= timedelta(days=month_start.weekday())
            loaded = await loader(
                since=month_start, until=end,
            )
            events = replace_events_window(loaded, service_id, end)
            month_events = [
                event for event in loaded
                if event.service_id == service_id
                and month_start <= event.event_date <= end
            ]
            range_cache = {}
            approvals = replacement_approvals(registry, service_id, events)
            hidden = schedule_plan.disabled_schedule_tasks(registry.list_service_tasks(service_id))
            sources = {}
            if month:
                # A personal shift may put a duty in the adjacent calendar month.
                moments = {event.event_date for event in month_events if event.event_date.weekday() != 6}
                if moments:
                    contacts, sources = replace_approved_details(
                        registry, service_id, {month: {"moments": moments}}, None, approvals, True,
                    )
                    if contacts is None:
                        raise ValueError("График изменился во время загрузки.")
            weeks = replace_weeks(events, service_id, range_cache, hidden, sources)
            month_weeks = replace_weeks(month_events, service_id, range_cache, hidden, sources)
            if month:
                weeks = [w for w in weeks if w["date"].replace(day=1) == month]
                month_weeks = [w for w in month_weeks if w["date"].replace(day=1) == month]
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            debug.exception("Не удалось загрузить график для замены")
            events = None
            weeks, month_weeks = [], []
        pending = {
            "operation": "service_replace",
            "actor_id": actor_id,
            "service_id": service_id,
            "session_id": secrets.token_urlsafe(9),
            "step": "replace_date",
            "events": events or [],
            "approvals": approvals if events else {},
            "hidden_tasks": hidden if events else set(),
            "graph_month": month,
            "weeks": weeks,
            "month_weeks": month_weeks,
            "label": service_label(service),
        }
        pending_inputs[actor_id] = pending
        chosen = next(
            (block for block in pending["weeks"] if block["date"] == week),
            None,
        )
        if chosen is not None:
            pending["week"] = chosen
            await show_replace_week(message, pending, notice)
            return
        title = f"🔁 {pending['label']} › График › Замены"
        if events is None:
            text = f"{title}\n{notice}\n⚠️ Не удалось загрузить график. Попробуйте позже."
        elif not pending["weeks"]:
            period = "выбранном месяце" if month else "этом и следующем месяце"
            text = f"{title}\n{notice}\n⚪ В {period} назначений в графике нет."
        else:
            prompt = period_prompt(block["kind"] for block in pending["weeks"])
            text = "\n".join(filter(None, [title, notice, f"Выберите {prompt}, затем задачу."]))
        buttons = [
            replace_button(f"🗓 {block['title']}", pending, "week", index)
            for index, block in enumerate(pending["weeks"])
        ]
        rows = period_buttons(buttons, [block["kind"] for block in pending["weeks"]])
        rows.append([replace_button("📅 К графику", pending, "graph")])
        await send_replace_screen(message, text, rows)

    async def show_replace_week(message: Message, pending: dict,
                                notice: str = "") -> None:
        """Неделя: все её задачи с датами и людьми, выбор задачи."""
        items = week_items(pending["week"], pending["service_id"])
        pending["items"] = items
        pending["step"] = "replace_week"
        for key in ("event", "task", "old_name", "task_people", "substitute"):
            pending.pop(key, None)
        lines = [f"🔁 {pending['label']} › График › Замены › {pending['week']['title']}"]
        if notice:
            lines.extend(["", notice])
        lines.extend(["", replace_month_text(pending), "", "ℹ️ Выберите задачу."])
        rows = [
            [replace_button(
                f"{task_emoji(task)} {task} · {replace_period(pending['week'], day, task, names)}"[:60],
                pending, "item", index,
            )]
            for index, (day, task, names) in enumerate(items)
        ]
        # A Monday can belong to the previous month's approved Sunday.
        # Use actual task dates, including overlapping source weeks.
        registry = service_registry()
        service_id = pending["service_id"]
        selected = {(moment, task) for moment, task, _ in items}
        months = sorted({
            (moment + timedelta(days=offset)).strftime("%Y-%m")
            for moment, _ in selected for offset in range(-6, 7)
            if (moment + timedelta(days=offset)).weekday() == 6
        })
        drafts = []
        people = None
        for month in months:
            plan = registry.get_schedule_plan(service_id, month)
            if not plan or plan.get("approved") is None or not plan.get("draft_changed"):
                continue
            if people is None:
                people = registry.readiness_people(service_id)
            if any((event.event_date, assignment.task) in selected
                   for event in schedule_plan.plan_events(plan, people)
                   for assignment in event.assignments):
                drafts.append(month)
        if drafts:
            lines.insert(1, "📝 Есть неутверждённые правки")
            for month in drafts:
                label = "Открыть черновик" + (f" · {month}" if len(drafts) > 1 else "")
                rows.append([readiness_button(label, "pedit", service_id, month.replace("-", ""))])
        rows.append(replace_bottom(pending, back="weeks"))
        await send_replace_screen(message, "\n".join(lines), rows)

    async def show_replace_task_people(message: Message, pending: dict) -> None:
        """В задаче несколько человек — кого заменить."""
        pending.pop("old_name", None)
        pending["step"] = "replace_person"
        rows = [
            [replace_button(f"👤 {name}", pending, "person", index)]
            for index, name in enumerate(pending["task_people"])
        ]
        rows.append(replace_bottom(pending))
        await send_replace_screen(
            message,
            f"{replace_path(pending)}\n\n"
            f"{replace_month_text(pending)}\n\n"
            f"«{pending['task']}» · {selected_replace_period(pending)}"
            "\n\nℹ️ Кого нужно заменить?",
            rows,
        )

    def replace_candidates(registry, pending: dict) -> list[dict]:
        """Люди служения с этой задачей, которых нет в ней на эту дату."""
        service_id, task = pending["service_id"], pending["task"]
        busy = {
            item.name for item in pending["event"].assignments
            if item.task == task
        }
        candidates = []
        for member in registry.list_service_members(service_id):
            if task in member["tasks"] and member["name"] not in busy:
                candidates.append({
                    "name": member["name"],
                    "telegram_id": member["telegram_id"],
                    "username": member["username"] or "",
                })
        for contact in registry.list_responsible_contacts(
            context.admin_id, service_id
        ):
            if contact["task"] == task and contact["name"] not in busy:
                candidates.append({
                    "name": contact["name"],
                    "telegram_id": contact["telegram_id"],
                    "username": contact["username"] or "",
                })
        return list(unambiguous_contacts(candidates, by_task=False).values())

    async def show_replace_candidates(
        message: Message, actor_id: int, pending: dict
    ) -> None:
        registry = service_registry()
        candidates = replace_candidates(registry, pending)
        pending["candidates"] = candidates
        pending["step"] = "replace_candidate"
        rows = [
            [replace_button(
                f"{'✅' if item['telegram_id'] else '⚪'} {item['name']}",
                pending, "pick", index,
            )]
            for index, item in enumerate(candidates)
        ]
        rows.append([replace_button("👤 Выбрать пользователя Telegram", pending, "tg")])
        if len(pending.get("task_people", [])) > 1:
            rows.append([replace_button("⬅️ К людям", pending, "people")])
        rows.append(replace_bottom(pending))
        text = (
            f"{replace_path(pending)}\n\n"
            f"{replace_month_text(pending)}\n\n"
            f"«{pending['task']}» · "
            f"{selected_replace_period(pending)}\n"
            f"Вместо: {pending['old_name']}\n\n"
            + (
                "ℹ️ Выберите, кто заменит (люди служения с этой задачей; ⚪ — "
                "без Telegram), или выберите пользователя Telegram."
                if candidates
                else "ℹ️ В составе служения нет других людей с этой задачей — "
                "выберите пользователя Telegram."
            )
        )
        await send_replace_screen(message, text, rows, paged=len(rows) > 10)

    def replacement_summary(option, *, usernames=False):
        changes = option["changes"]
        lines = []
        for day in dict.fromkeys(item["event_date"] for item in changes):
            if len(changes) > 1 or not usernames:
                lines.append(f"📅 {day:%d.%m.%Y}")
            day_changes = [c for c in changes if c["event_date"] == day]
            for change in day_changes:
                person = change["substitute"]
                label = person_label(person["name"], person.get("username")) if usernames else person["name"]
                lines.append(f"{change['task']}: {label} вместо {change['old_name']}")
            duty = option["duty"]
            if duty and all(c["task"] != duty for c in day_changes):
                old = option["duty_before"].get(day) or "не назначен"
                lines.append(f"{duty}: {old} (без изменений)")
        return "\n".join(lines)

    def needs_batch(option):
        first = option["changes"][0]
        return len(option["changes"]) > 1 or option["duty"] is not None or any(
            t["name"] == first["task"] and t.get("requires_any")
            for t in first["expected_tasks"]
        )

    async def show_replace_confirm(message: Message, pending: dict, *, group=None, choice=None) -> None:
        registry = service_registry()
        pending["session_id"] = secrets.token_urlsafe(9)
        pending["step"] = "replace_options"
        if group is None:
            try:
                pending["options"] = replacement_options.build_options(
                    registry, pending["service_id"], pending["event"].event_date, pending["task"],
                    pending["old_name"], pending["substitute"], pending["events"],
                )
            except (ValueError, sqlite3.Error, StaleTogetherConfirmation):
                debug.exception("Не удалось проверить варианты замены")
                pending["options"] = []
        options = pending["options"]
        if not options:
            await send_replace_screen(message, replace_path(pending) +
                "\n⚠️ Не удалось проверить назначения. Откройте свежий график.",
                [[replace_button("⬅️ К датам", pending, "dates")]])
            return
        groups = list(dict.fromkeys(item["swap_date"] for item in options))
        heading = replace_path(pending) + "\n\n"
        back = replace_button("⬅️ Назад", pending, "candidates")
        if group is None and len(groups) > 1:
            rows = []
            for index, day in enumerate(groups):
                label = (f"🔄 Обменять даты {pending['event'].event_date:%d.%m} и {day:%d.%m}" if day
                         else f"Заменить только {pending['event'].event_date:%d.%m}")
                rows.append([replace_button(label, pending, "swap", index)])
            rows.append([back])
            await send_replace_screen(
                message, heading + replacement_summary(options[0]) +
                f"\n\n{pending['substitute']['name']} уже выполняет эту задачу в другие дни. "
                "Выберите разовую замену или обмен датами.", rows, paged=len(rows) > 6,
            )
            return
        group = group if group is not None else 0
        pending["option_group"] = group
        variants = [item for item in options if item["swap_date"] == groups[group]]
        if len(groups) > 1:
            back = replace_button("⬅️ Назад", pending, "swaps")
        if choice is None and len(variants) > 1:
            base = variants[0]
            text = heading + replacement_summary(base) + f"\n\nЧто сделать с задачей «{base['duty']}»?"
            rows = []
            for index, item in enumerate(variants):
                label = ("🔄 Обменять даты связанной задачи" if item["swap_date"] else "Заменить тоже"
                         ) if item["duty_changed"] else "Оставить как есть"
                if item["error"]:
                    text += f"\n\n⚠️ «{label}» недоступно. {item['error']}"
                else:
                    rows.append([replace_button(label, pending, "duty", index)])
            await send_replace_screen(message, text, rows + [[back]])
            return
        if len(variants) > 1:
            back = replace_button("⬅️ Назад", pending, "swap", group)
        option = variants[choice or 0]
        if option["error"]:
            await send_replace_screen(message, heading + replacement_summary(option)
                                      + "\n\n⚠️ " + option["error"], [[back], replace_bottom(pending)])
            return
        changes = option["changes"]
        try:
            together = together_approval.check_replacements(registry, pending["service_id"], changes)
        except (ValueError, sqlite3.Error):
            await send_replace_screen(message, heading + "⚠️ Не удалось проверить назначения. Обновите график.",
                                      [[replace_button("⬅️ К датам", pending, "dates")]])
            return
        pending["step"] = "replace_confirm"
        pending["chosen_option"] = option
        pending["option_approval"] = together
        pending["confirm_no"] = pending.get("confirm_no", 0) + 1
        label = "✅ Назначить" if len(changes) == 1 else "✅ Подтвердить изменения"
        if option["outside_team"]:
            label = "✅ Назначить вне смены"
        rows = [[replace_button("⚠️ Назначить с расхождением" if together.warnings else label,
                                pending, "confirm", pending["confirm_no"])]]
        if option["outside_team"] or together.warnings or len(changes) > 1:
            rows.append([back])
        else:
            rows[0].append(back)
        rows.append(replace_bottom(pending))
        if len(changes) == 1:
            heading += replace_month_text(pending) + "\n\nПодтвердите замену\n"
            heading += f"🗓 {selected_replace_period(pending)}\n"
        else:
            heading += "Проверьте назначения\n"
        text = heading + replacement_summary(option, usernames=True)
        if len(changes) == 1:
            text += "\n\nℹ️ Замена действует только на эту дату и главнее графика."
        else:
            text += "\n\nℹ️ Изменения будут сохранены вместе."
        text += " Чат служения, админы и заменяющие получат сообщение."
        await send_replace_screen(message, "\n\n".join([text, *option["warnings"], *together.warnings]), rows)

    async def ask_replace_telegram_user(message: Message, actor_id: int, pending: dict) -> None:
        pending["step"] = "await_user"
        for request_id, share in list(pending_shares.items()):
            if share[0] == actor_id and share[1] == "service_replace":
                pending_shares.pop(request_id, None)
        request_id = new_share_request_id()
        pending_shares[request_id] = (
            actor_id, "service_replace", pending["service_id"],
            pending["task"], pending["old_name"],
        )
        keyboard = ReplyKeyboardMarkup(
            keyboard=[
                [KeyboardButton(
                    text="Выбрать пользователя",
                    request_users=KeyboardButtonRequestUsers(
                        request_id=request_id, user_is_bot=False,
                        max_quantity=1, request_name=True,
                        request_username=True,
                    ),
                )],
                [KeyboardButton(text=CONTACT_BACK_TEXT)],
                [
                    KeyboardButton(text=replace_bottom(pending)[0].text),
                    KeyboardButton(text="📅 К графику"),
                ],
            ],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        await _send_dialog(
            message,
            f"{replace_path(pending)}\n\n"
            f"{replace_month_text(pending)}\n\n"
            f"Нажмите кнопку и выберите, кто заменит {pending['old_name']} "
            f"(«{pending['task']}»). «{CONTACT_BACK_TEXT}» — вернуться к "
            "списку заменяющих.",
            reply_markup=keyboard,
            parse_mode=None,
        )

    async def on_replace_user_shared(message: Message, share: tuple) -> None:
        actor_id = message.from_user.id
        pending = pending_inputs.get(actor_id)
        if (
            pending is None
            or pending.get("operation") != "service_replace"
            or pending.get("step") != "await_user"
            or pending.get("service_id") != share[2]
            or pending.get("old_name") != share[4]
        ):
            await _send_dialog(
                message, "Выбор устарел. Откройте «🔁 Замены» заново.",
                parse_mode=None, reply_markup=ReplyKeyboardRemove(),
            )
            return
        user = message.users_shared.users[0]
        registry = service_registry()
        known = registry.service_person(
            pending["service_id"], user.user_id, pending["task"]
        )
        full_name = " ".join(
            part for part in (
                user.first_name or "", getattr(user, "last_name", "") or "",
            ) if part
        )
        name = (known or {}).get("name") or full_name or (
            f"@{user.username}" if user.username else "Участник"
        )
        busy = {
            item.name for item in pending["event"].assignments
            if item.task == pending["task"]
        }
        if name in busy:
            await _send_dialog(
                message,
                "❌ Это тот же человек, которого нужно заменить."
                if name == pending["old_name"]
                else f"❌ {name} уже в задаче «{pending['task']}» на эту дату.",
                parse_mode=None, reply_markup=ReplyKeyboardRemove(),
            )
            await show_replace_candidates(message, actor_id, pending)
            return
        pending["substitute"] = {
            "name": name,
            "telegram_id": user.user_id,
            "username": (known or {}).get("username") or user.username or "",
        }
        await message.answer("Пользователь выбран.", reply_markup=ReplyKeyboardRemove())
        await show_replace_confirm(message, pending)

    @admin_router.callback_query(F.data.startswith("rpl:"))
    async def on_replace_action(callback: CallbackQuery) -> None:
        if not callback.from_user or not callback.message:
            await _answer_callback(callback)
            return
        parts = (callback.data or "").split(":", 3)
        actor_id = callback.from_user.id
        pending = pending_inputs.get(actor_id)
        if (
            len(parts) != 4
            or pending is None
            or pending.get("operation") != "service_replace"
            or pending.get("session_id") != parts[1]
        ):
            await _answer_callback(callback, "⚠️ Экран устарел. Откройте «🔁 Замены» заново.")
            return
        _, _, action, arg = parts
        service_id = pending["service_id"]
        registry = service_registry()
        if registry is None or not is_service_admin(actor_id, service_id):
            await _answer_callback(callback, "❌ Недостаточно прав.")
            return

        def pick(items: list, raw: str):
            try:
                return items[int(raw)]
            except (ValueError, IndexError):
                return None

        step = pending.get("step")
        selected = bool(pending.get("old_name"))
        message = callback.message
        if action in {"graph", "card"}:
            # «📅 К графику» — раздел «📅 График» (замены теперь там).
            await clean_and_clear_pending_actor(actor_id)
            await show_month_graph(message, actor_id, service_id, month=pending.get("graph_month"))
        elif action == "dates":
            await open_replace_dates(message, actor_id, service_id, month=pending.get("graph_month"))
        elif pending.get("hidden_tasks", set()) != schedule_plan.disabled_schedule_tasks(
            registry.list_service_tasks(service_id)
        ):
            await open_replace_dates(
                message, actor_id, service_id, "⚠️ Состав задач изменился. Выберите дату заново.",
                month=pending.get("graph_month"),
            )
        elif action == "week":
            block = pick(pending.get("weeks", []), arg)
            if block is None:
                await _answer_callback(callback, "⚠️ Неделя устарела.")
                return
            pending["week"] = block
            await show_replace_week(message, pending)
        elif action == "weekback" and "week" in pending:
            await show_replace_week(message, pending)
        elif action == "item" and "week" in pending:
            item = pick(pending.get("items", []), arg)
            event = item and next(
                (
                    event for event in pending["events"]
                    if event.event_date == item[0]
                ),
                None,
            )
            if event is None:
                await _answer_callback(callback, "⚠️ Выбор устарел.")
                return
            pending["event"] = event
            pending["task"] = item[1]
            pending["task_people"] = list(item[2])
            if len(item[2]) == 1:
                pending["old_name"] = item[2][0]
                await show_replace_candidates(message, actor_id, pending)
            else:
                await show_replace_task_people(message, pending)
        elif action == "people" and step == "replace_candidate":
            await show_replace_task_people(message, pending)
        elif action == "person" and step == "replace_person":
            name = pick(pending.get("task_people", []), arg)
            if name is None:
                await _answer_callback(callback, "⚠️ Выбор устарел.")
                return
            pending["old_name"] = name
            await show_replace_candidates(message, actor_id, pending)
        elif action in {"swap", "swaps", "duty"} and step in {"replace_options", "replace_confirm"} and selected:
            options = pending.get("options", [])
            groups = list(dict.fromkeys(item["swap_date"] for item in options))
            group = pending.get("option_group", 0)
            if action == "swaps":
                await show_replace_confirm(message, pending)
            elif action == "swap" and arg.isdecimal() and int(arg) < len(groups):
                await show_replace_confirm(message, pending, group=int(arg))
            elif (action == "duty" and arg.isdecimal() and group < len(groups)
                  and int(arg) < sum(item["swap_date"] == groups[group] for item in options)):
                await show_replace_confirm(message, pending, group=group, choice=int(arg))
            else:
                await _answer_callback(callback, "⚠️ Выбор устарел.")
                return
        elif action == "candidates" and step in {"replace_confirm", "replace_options"} and selected:
            await show_replace_candidates(message, actor_id, pending)
        elif action == "pick" and step == "replace_candidate" and selected:
            candidate = pick(pending.get("candidates", []), arg)
            if candidate is None:
                await _answer_callback(callback, "⚠️ Выбор устарел.")
                return
            pending["substitute"] = dict(candidate)
            await show_replace_confirm(message, pending)
        elif action == "tg" and step == "replace_candidate" and selected:
            await ask_replace_telegram_user(message, actor_id, pending)
        elif action == "confirm" and step == "replace_confirm" and selected:
            if arg != str(pending.get("confirm_no")):
                await _answer_callback(callback, "⚠️ Экран устарел. Откройте подтверждение заново.")
                return
            substitute = pending["substitute"]
            event = pending["event"]
            option = pending["chosen_option"]
            changes = option["changes"]
            return_week = pending.get("week", {}).get("date")
            pending["step"] = "replace_assigning"
            try:
                affected = {item["event_date"] for item in changes}
                stamps = replacement_approvals(
                    registry, service_id, [e for e in pending["events"] if e.event_date in affected],
                )
                if any(pending["approvals"].get(month) != value for month, value in stamps.items()):
                    raise StaleTogetherConfirmation("График изменился.")
                together = together_approval.check_replacements(registry, service_id, changes)
                if any(c["event_date"] < datetime.now(context.timezone).date() for c in changes):
                    raise StaleTogetherConfirmation("Назначения изменились.")
                if together.warnings != pending["option_approval"].warnings:
                    await show_replace_confirm(message, pending)
                    await _answer_callback(callback, "Связанные назначения изменились. Проверьте подтверждение.")
                    return
                if needs_batch(option) and together != pending["option_approval"]:
                    raise StaleTogetherConfirmation("Назначения изменились.")
                if needs_batch(option):
                    done = await assign_replacement_batch(
                        context.bot, registry, registry.get_service(service_id), changes,
                        actor_id=actor_id, admin_actor_id=context.admin_id, logger=debug,
                        report_limit=TELEGRAM_TEXT_LIMIT, expected_together=together.revisions,
                        expected_approvals=stamps,
                        cancel_replacement_close=getattr(context, "cancel_replacement_close", None),
                    )
                else:
                    done = await admin_assign_replacement(
                        actor_id, service_id, event.event_date, pending["task"],
                        pending["old_name"], substitute, expected_together=together.revisions,
                        old_telegram_id=changes[0]["old_telegram_id"], expected_approvals=stamps,
                    )
                notice = ("✅ Замена назначена\n" + replacement_summary(option) if done else
                          "ℹ️ Назначения изменились или эту замену уже назначили. Проверьте график.")
                if done and option["swap_date"] is not None:
                    return_week = None
            except StaleTogetherConfirmation:
                notice = "⚠️ Связанные назначения изменились. Проверьте график и выберите замену заново."
            except (ValueError, PermissionError) as exc:
                notice = f"⚠️ Замена не выполнена. {exc}"
            except Exception:  # noqa: BLE001
                debug.exception("Не удалось назначить замену с экрана")
                notice = "⚠️ Не удалось подтвердить замену. Проверьте актуальный график."
            await open_replace_dates(
                message, actor_id, service_id, notice,
                week=return_week, month=pending.get("graph_month"),
            )
        else:
            await _answer_callback(callback, "⚠️ Этот экран уже устарел.")
            return
        await _answer_callback(callback)

    async def task_names_on_date(service_id: str, event_date, task: str) -> list:
        """Кто стоит в задаче на дату (график с заменами)."""
        loader = getattr(context, "load_upcoming_service_events", None)
        if loader is None:
            return []
        events = await loader(until=max(event_date, replace_window_end()))
        return [
            item.name
            for event in events
            if event.service_id == service_id and event.event_date == event_date
            for item in event.assignments
            if item.task == task and item.name
        ]

    @admin_router.message(Command("change"))
    async def on_change_command(message: Message) -> None:
        """/change {задача} @username [дд.мм] — замена от админа.

        Есть запрос (участник нажал «Не смогу», ответ на опрос) — замена
        по нему. Иначе — безусловно: на указанную или ближайшую дату, где у
        задачи один ответственный."""
        if not message.from_user:
            return
        registry = service_registry()
        if registry is None:
            return
        reply = lambda text: message.answer(text, parse_mode=None)  # noqa: E731
        today = datetime.now(context.timezone).date()
        try:
            task_text, username, event_date = parse_change_args(
                (message.text or "").partition(" ")[2], today
            )
        except ValueError as exc:
            await reply(f"ℹ️ {exc}")
            return
        is_private = message.chat.type == ChatType.PRIVATE

        def in_this_chat(service_id: str, chat_id: int | None = None) -> bool:
            if is_private or chat_id == message.chat.id:
                return True
            service = registry.get_service(service_id) or {}
            return service.get("group_chat_id") == message.chat.id

        # 1. Запрос замены: ответ на опрос или невыполненный запрос задачи.
        polls = []
        reply_to = getattr(message, "reply_to_message", None)
        if not is_private and reply_to is not None:
            poll = registry.replacement_poll_by_message(
                message.chat.id, reply_to.message_id
            )
            if poll is not None and (poll["filled"] or not poll["current_task"]):
                await reply("ℹ️ Этот поиск замены уже завершён.")
                return
            if (
                poll is not None and event_date is not None
                and poll["event_date"] != event_date.isoformat()
            ):
                await reply(
                    f"ℹ️ Этот опрос — на {date.fromisoformat(poll['event_date']):%d.%m}, "
                    f"а в команде указано {event_date:%d.%m}. Уберите дату или "
                    "отправьте команду без ответа на опрос."
                )
                return
            if poll is not None:
                polls = [poll]
        if not polls:
            polls = [
                poll
                for poll in registry.list_unfilled_replacement_requests(
                    today.isoformat()
                )
                if normalized_name(poll["task"]) == normalized_name(task_text)
                and (event_date is None or poll["event_date"] == event_date.isoformat())
                and in_this_chat(poll["service_id"], poll["chat_id"])
            ]
        # Запросы чужих служений не мешают замене в своих.
        foreign_polls = [
            poll for poll in polls
            if not is_service_admin(message.from_user.id, poll["service_id"])
        ]
        polls = [poll for poll in polls if poll not in foreign_polls]
        # 2. Без запроса — задача служения на дату по графику.
        targets = [
            (poll["service_id"], date.fromisoformat(poll["event_date"]),
             poll["task"], [poll["old_name"]])
            for poll in polls
        ]
        if not targets:
            loader = getattr(context, "load_upcoming_service_events", None)
            try:
                events = await loader(until=replace_window_end()) if loader else []
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                debug.exception("Не удалось загрузить график для /change")
                await reply("⚠️ Не удалось загрузить график. Попробуйте позже.")
                return
            nearest: dict[str, tuple] = {}
            first_any: dict[str, tuple] = {}
            for event in events or []:
                if not in_this_chat(event.service_id) or event.event_date < today:
                    continue
                if event_date is not None and event.event_date != event_date:
                    continue
                matched = [
                    assignment for assignment in event.assignments
                    if normalized_name(assignment.task) == normalized_name(task_text)
                    and assignment.name and not assignment.is_informational
                ]
                if not matched:
                    continue
                target = (
                    event.service_id, event.event_date, matched[0].task,
                    list(dict.fromkeys(item.name for item in matched)),
                )
                # Без даты — ближайшая дата с одним ответственным; если
                # таких нет, первая (с подсказкой выбрать в «🔁 Замены»).
                first_any.setdefault(event.service_id, target)
                if len(target[3]) == 1 and event.service_id not in nearest:
                    nearest[event.service_id] = target
            targets = list({**first_any, **nearest}.values())
        if not targets and foreign_polls:
            await reply(
                "❌ Назначить замену может только админ служения: "
                + service_admins_text(registry, foreign_polls[0]["service_id"])
            )
            return
        if not targets:
            when = f" на {event_date:%d.%m.%Y}" if event_date else ""
            await reply(
                f"ℹ️ В графике{when} нет задачи «{task_text}» с ответственным."
            )
            return
        allowed = [
            target for target in targets
            if is_service_admin(message.from_user.id, target[0])
        ]
        if not allowed:
            await reply(
                "❌ Назначить замену может только админ служения: "
                + service_admins_text(registry, targets[0][0])
            )
            return
        if len(allowed) > 1:
            choices = "; ".join(
                f"{(registry.get_service(item[0]) or {}).get('name', item[0])} · "
                f"{item[1]:%d.%m}" for item in allowed
            )
            await reply(
                f"ℹ️ Задача «{task_text}» есть в нескольких местах: {choices}. "
                "Ответьте командой на нужный опрос, укажите дату или "
                "откройте «📅 График» → «🔁 Замены»."
            )
            return
        service_id, target_date, task, names = allowed[0]
        if len(names) != 1:
            await reply(
                f"ℹ️ В задаче «{task}» {target_date:%d.%m} несколько человек: "
                f"{', '.join(names)}. Выберите, кого заменить, в «📅 График» "
                "→ «🔁 Замены»."
            )
            return
        substitute = substitute_by_username(registry, service_id, task, username)
        if substitute is None:
            await reply(
                f"❌ @{username} не найден в составе служения. Сначала "
                "привяжите человека к Telegram (/service_contact) или "
                "выберите его в «📅 График» → «🔁 Замены»."
            )
            return
        if substitute["name"] == names[0]:
            await reply("❌ Это тот же человек, которого нужно заменить.")
            return
        try:
            busy = await task_names_on_date(service_id, target_date, task)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            debug.exception("Не удалось проверить назначения для /change")
            busy = []
        if substitute["name"] in busy:
            await reply(
                f"❌ {substitute['name']} уже в задаче «{task}» на "
                f"{target_date:%d.%m} — выберите другого человека."
            )
            return
        together = together_approval.check_replacement(
            registry, service_id, target_date, task, names[0], substitute,
        )
        if together.warnings:
            await reply(
                (("\n\n".join(together.warnings) + "\n\n") if is_private else "")
                + "⚠️ Замена нарушит совместное служение «Вместе». "
                "Для подтверждения откройте в личном чате бота «📅 График» → «🔁 Замены»."
            )
            return
        try:
            done = await admin_assign_replacement(
                message.from_user.id, service_id, target_date, task,
                names[0], substitute,
                expected_together=together.revisions,
                request_id=polls[0]["poll_id"] if polls else None,
            )
        except StaleTogetherConfirmation:
            await reply("⚠️ Связанные назначения изменились. Откройте «📅 График» → «🔁 Замены» заново.")
            return
        except Exception:  # noqa: BLE001
            debug.exception("Не удалось назначить замену")
            await reply("❌ Не удалось назначить замену. Подробности в журнале.")
            return
        if not done:
            await reply("ℹ️ Поиск замены уже завершён.")
            return
        await reply(
            f"✅ Замена назначена: «{task}» {target_date:%d.%m.%Y} — "
            f"{person_label(substitute['name'], substitute['username'])} "
            f"вместо {names[0]}."
        )

    @admin_router.message(Command("here"))
    async def on_here_command(message: Message) -> None:
        """Выбор темы чата служения: /here [служение] в нужной теме группы."""
        if not message.from_user:
            return
        if message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
            await message.answer(
                "Отправьте /here в нужной теме группы служения: туда будут "
                "приходить напоминания.",
                parse_mode=None,
            )
            return
        registry = service_registry()
        if registry is None:
            return
        services_in_chat = [
            service for service in registry.list_services()
            if service["group_chat_id"] == message.chat.id
        ]
        if not services_in_chat:
            await message.answer(
                "К этому чату не привязано ни одно служение.", parse_mode=None
            )
            return
        argument = normalized_name(
            (message.text or "").partition(" ")[2]
        )
        bound = services_in_chat
        if argument:
            bound = [
                service for service in services_in_chat
                if argument == normalized_name(service["id"])
            ] or [
                service for service in services_in_chat
                if argument in {
                    normalized_name(service["name"]),
                    *(normalized_name(alias) for alias in service["aliases"]),
                }
            ]
        if len(bound) != 1:
            choices = ", ".join(
                f"/here {service['id']} ({service['name']})"
                for service in services_in_chat
            )
            await message.answer(
                (
                    "Служение не найдено в этом чате. "
                    if argument
                    else "К чату привязано несколько служений. "
                )
                + f"Укажите служение: {choices}",
                parse_mode=None,
            )
            return
        service = bound[0]
        thread_id = (
            message.message_thread_id
            if getattr(message, "is_topic_message", False)
            else None
        )
        try:
            registry.set_group_thread(
                message.from_user.id, service["id"], message.chat.id, thread_id
            )
        except PermissionError:
            await message.answer(
                "Тему может выбрать только администратор служения.",
                parse_mode=None,
            )
            return
        except (ValueError, sqlite3.Error) as exc:
            debug.warning("Не удалось сохранить тему чата: %s", exc)
            await message.answer(
                "Не удалось сохранить тему чата.", parse_mode=None
            )
            return
        await message.answer(
            f"✅ Напоминания «{service['name']}» будут приходить "
            + ("в эту тему." if thread_id else "в общую тему чата."),
            parse_mode=None,
        )
        await refresh_card_after_here(message.from_user.id, service["id"])

    async def refresh_card_after_here(actor_id: int, service_id: str) -> None:
        """В личном чате: подтверждение и свежая карточка вместо старой."""
        registry = service_registry()
        service = service_by_id(registry, service_id) if registry else None
        if service is None:
            return
        # Тип чата не «private»: _send_dialog не трогает меню и состояние
        # других сценариев админа, открытых в личном чате.
        private = SimpleNamespace(
            chat=SimpleNamespace(id=actor_id, type=SERVICE_CARD_CHAT_TYPE),
            answer=lambda text, **kwargs: context.bot.send_message(
                actor_id, text, **kwargs
            ),
        )
        previous = last_service_cards.get((actor_id, service_id))
        # Привязка живёт только до следующего личного экрана. Отдельный билет
        # различает два одновременных /here в одном поколении навигации.
        cards = refreshed_card_ids.setdefault(actor_id, {})
        key = (actor_id, service_id)
        ticket = object()
        refresh_tickets[key] = ticket

        def valid():
            return refreshed_card_ids.get(actor_id) is cards and refresh_tickets.get(key) is ticket

        thread_id = service.get("group_thread_id")
        try:
            await context.bot.send_message(
                actor_id,
                f"✅ Тема чата сохранена · {service['name']}\n"
                + (
                    "Напоминания и подтверждения будут приходить в выбранную "
                    "тему."
                    if thread_id
                    else "Напоминания будут приходить в общую тему чата."
                ),
                parse_mode=None,
            )
            if not valid() or not await send_service_card(private, actor_id, service, refresh_valid=valid):
                return
        except Exception:  # noqa: BLE001
            # Например, личный чат с ботом не начат — хватит ответа в группе.
            debug.warning(
                "Не удалось обновить карточку служения в личном чате",
                exc_info=True,
            )
            return
        finally:
            if refresh_tickets.get(key) is ticket:
                refresh_tickets.pop(key, None)
        if previous is not None:
            chat_id, message_ids = previous
            state = nav_state.get(actor_id)
            fresh = refreshed_card_ids.get(actor_id, {}).get(service_id)
            if fresh is not None and state and state.get("screen") in message_ids:
                state["screen"] = fresh
            for message_id in message_ids:
                await clean_previous_menu_by_id(
                    context.bot, chat_id, message_id, debug
                )

    @admin_router.message(Command("my_schedule"))
    async def on_my_schedule(message: Message) -> None:
        if not message.from_user or message.chat.type != ChatType.PRIVATE:
            return
        await clean_and_clear_pending_actor(message.from_user.id)
        await open_my_schedule(message, message.from_user.id)

    @admin_router.message(Command("my_notifications"))
    async def on_my_notifications(message: Message) -> None:
        if not message.from_user or message.chat.type != ChatType.PRIVATE:
            return
        await open_my_notifications(message, message.from_user.id)

    async def open_my_notifications(message: Message, actor_id: int) -> None:
        await invalidate_personal_session(actor_id)
        registry = service_registry()
        if registry is None:
            await _send_dialog(
                message,
                "Реестр настроек служений недоступен. Попробуйте позже.",
                parse_mode=None,
            )
            return
        try:
            if not registry.list_user_services(actor_id):
                await _send_dialog(
                    message,
                    "ℹ️ Вы пока не привязаны ни к одной задаче. "
                    "Обратитесь к администратору служения.",
                    parse_mode=None,
                )
                return
            state = {
                "operation": "my_notifications",
                "session_id": secrets.token_urlsafe(8),
                "levels": [{"name": "summary", "page": 0}],
            }
            pending_inputs[actor_id] = state
            await render_current_personal_level(
                message, actor_id, state, clean_previous=False
            )
        except (sqlite3.Error, ValueError):
            debug.exception("Не удалось открыть личные уведомления")
            await _send_dialog(
                message, "Не удалось открыть настройки личных уведомлений.",
                parse_mode=None,
            )

    @admin_router.callback_query(F.data.startswith("pmn:"))
    async def on_personal_notifications_callback(
        callback: CallbackQuery,
    ) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback)
            return
        parts = callback.data.split(":")
        if len(parts) != 3:
            await _answer_callback(callback, "⚠️ Действие устарело.")
            return
        _, session_id, token = parts
        action = pending_personal_actions.pop(token, None)
        actor_id = callback.from_user.id
        state = pending_inputs.get(actor_id)
        if (
            action is None
            or action[0] != actor_id
            or action[1] != session_id
            or state is None
            or action[2] != state.get("screen_id")
            or state.get("operation") not in {
                "my_notifications", "my_notifications_input"
            }
            or state.get("session_id") != session_id
        ):
            await _answer_callback(callback, "⚠️ Меню устарело. Откройте /my_notifications.")
            return
        _, _, _, action_name, payload = action
        notice: str | None = None
        registry = service_registry()
        if registry is None:
            await _answer_callback(callback, "❌ Реестр настроек недоступен.")
            return
        try:
            if action_name == "finish":
                await finish_personal_session(actor_id)
                await _answer_callback(callback, "Меню закрыто")
                return
            if state.get("operation") == "my_notifications_input":
                state["operation"] = "my_notifications"
                state.pop("input", None)
            current = state["levels"][-1]
            if action_name == "page":
                current["page"] = payload["page"]
            elif action_name == "back":
                pop_personal_level(state)
            elif action_name == "open_service":
                service_id = payload["service_id"]
                if service_id not in registry.list_user_services(actor_id):
                    raise ValueError("Вы не привязаны к этому служению.")
                push_personal_level(state, {"name": "service", "service_id": service_id})
            elif action_name == "toggle_service":
                service_id = payload["service_id"]
                if service_id not in registry.list_user_services(actor_id):
                    raise ValueError("Вы не привязаны к этому служению.")
                enabled = registry.get_user_notifications_enabled(actor_id, service_id)
                if not enabled:
                    problem = await ensure_default_personal_rule(
                        registry, actor_id, service_id, state
                    )
                    if problem:
                        raise ValueError(problem)
                registry.set_user_notifications_enabled(
                    actor_id, service_id, not enabled
                )
            elif action_name == "bulk":
                if not payload["enabled"]:
                    registry.set_user_notifications_all(actor_id, False)
                else:
                    failed: dict[str, list[str]] = {}
                    for service_id in registry.list_user_services(actor_id):
                        problem = await ensure_default_personal_rule(
                            registry, actor_id, service_id, state
                        )
                        if problem is None:
                            registry.set_user_notifications_enabled(
                                actor_id, service_id, True
                            )
                        else:
                            service = service_by_id(registry, service_id)
                            failed.setdefault(problem, []).append(
                                service_label(service) if service else service_id
                            )
                    if failed:
                        notice = "⚠️ Не включено: " + "; ".join(
                            f"{', '.join(labels)} — "
                            f"{PERSONAL_PROBLEM_SHORT.get(problem, problem)}"
                            for problem, labels in failed.items()
                        ) + "."
            elif action_name == "open_month":
                push_personal_level(state, {"name": "month"})
            elif action_name == "toggle_month":
                month = registry.get_month_summary(actor_id)
                registry.set_month_summary(
                    actor_id, enabled=not month["enabled"]
                )
                notice = (
                    "Сводка на месяц выключена" if month["enabled"]
                    else "Сводка на месяц включена"
                )
            elif action_name == "month_time_pick":
                registry.set_month_summary(
                    actor_id, enabled=True, days=payload["days"],
                    time=payload["reminder_time"],
                )
                notice = "Время сводки сохранено"
            elif action_name == "open_rule":
                personal_rule(
                    registry, actor_id, payload["service_id"],
                    payload["schedule_id"],
                )
                push_personal_level(state, {
                    "name": "rule", "service_id": payload["service_id"],
                    "schedule_id": payload["schedule_id"],
                })
            elif action_name == "toggle_rule":
                rule = personal_rule(
                    registry, actor_id, payload["service_id"],
                    payload["schedule_id"],
                )
                registry.update_schedule(rule["id"], enabled=not rule["enabled"])
                if not rule["enabled"] and not registry.get_user_notifications_enabled(
                    actor_id, payload["service_id"]
                ):
                    # Флаг служения включил бы и все остальные напоминания.
                    notice = (
                        "Напоминание включено, но личные уведомления служения "
                        "выключены — включите их на экране служения"
                    )
            elif action_name == "copy_rule":
                rule = personal_rule(
                    registry, actor_id, payload["service_id"],
                    payload["schedule_id"],
                )
                if rule["task"] not in await current_personal_tasks(
                    registry, actor_id, payload["service_id"], state
                ):
                    raise ValueError("Вы больше не привязаны к этой задаче.")
                # Копия выключена: два одинаковых напоминания не придут, пока
                # у копии не изменят время и не включат её.
                body = shortened_user_body(rule["body"])
                copy = registry.add_schedule(
                    rule["text_id"], rule["reminder_days"],
                    rule["reminder_time"], origin="user", body=body or None,
                    enabled=False,
                )
                pop_personal_level(state)
                push_personal_level(state, {
                    "name": "rule", "service_id": payload["service_id"],
                    "schedule_id": copy["id"],
                })
                notice = "Копия создана выключенной — измените время и включите её"
            elif action_name in {"delete_rule", "confirm_delete_rule", "reset_rule_text"}:
                rule = personal_rule(
                    registry, actor_id, payload["service_id"],
                    payload["schedule_id"],
                )
                if rule["origin"] != "user":
                    raise ValueError("Напоминание админа можно только выключить.")
                if action_name == "delete_rule":
                    push_personal_level(state, {
                        "name": "delete_rule",
                        "service_id": payload["service_id"],
                        "schedule_id": rule["id"],
                    })
                elif action_name == "confirm_delete_rule":
                    registry.delete_schedule(rule["id"])
                    pop_personal_level(state)
                    pop_personal_level(state)
                else:
                    registry.update_schedule(rule["id"], body=None)
            elif action_name in {
                "rule_time", "rule_text", "add_time_input", "month_time_input",
            }:
                if action_name not in {"add_time_input", "month_time_input"}:
                    rule = personal_rule(
                        registry, actor_id, payload["service_id"],
                        payload["schedule_id"],
                    )
                    if rule["origin"] != "user":
                        raise ValueError(
                            "Напоминание админа можно только выключить."
                        )
                state["operation"] = "my_notifications_input"
                state["screen_id"] = secrets.token_urlsafe(8)
                state["input"] = {"type": action_name, **payload}
                await clean_previous_personal_menu(state)
                prompt = (
                    "Отправьте текст напоминания. Заголовок бот добавит сам "
                    "по настройкам служения. Можно использовать поля "
                    "{name}, {task}, {service_name}, {sunday_date}, "
                    "{telegram_id}, {username}, {event_notes}."
                    if action_name == "rule_text"
                    else "Введите, за сколько дней до первого воскресенья "
                    "месяца (0–6) и во сколько прислать сводку, например: 2 18:30."
                    if action_name == "month_time_input"
                    else "Введите, за сколько дней до служения (0–6) и во "
                    "сколько напомнить, например: 1 18:30."
                )
                sent = await _send_dialog(
                    callback.message, prompt, parse_mode=None,
                    clean_previous=False,
                )
                if sent is not None:
                    state["menu_message_id"] = sent.message_id
                    state["menu_chat_id"] = callback.message.chat.id
                await _answer_callback(callback)
                return
            elif action_name == "add_rule":
                service_id = payload["service_id"]
                tasks = await current_personal_tasks(
                    registry, actor_id, service_id, state
                )
                if not tasks:
                    raise ValueError(PERSONAL_NO_TASKS)
                if len(tasks) == 1:
                    push_personal_level(state, {
                        "name": "add_time", "service_id": service_id,
                        "task": tasks[0],
                    })
                else:
                    push_personal_level(
                        state, {"name": "add_task", "service_id": service_id}
                    )
            elif action_name == "add_task_pick":
                if payload["task"] not in await current_personal_tasks(
                    registry, actor_id, payload["service_id"], state
                ):
                    raise ValueError("Вы больше не привязаны к этой задаче.")
                push_personal_level(state, {
                    "name": "add_time", "service_id": payload["service_id"],
                    "task": payload["task"],
                })
            elif action_name == "add_time_pick":
                rule = await add_own_personal_rule(
                    registry, actor_id, payload["service_id"], payload["task"],
                    payload["days"], payload["reminder_time"], state,
                )
                state["levels"] = [
                    level for level in state["levels"]
                    if level["name"] not in {"add_task", "add_time"}
                ]
                push_personal_level(state, {
                    "name": "rule", "service_id": payload["service_id"],
                    "schedule_id": rule["id"],
                })
                notice = "Напоминание добавлено. Задайте свой текст при желании"
            else:
                raise ValueError("Неизвестное действие личных уведомлений.")
            await render_current_personal_level(
                callback.message, actor_id, state
            )
        except PermissionError:
            await _answer_callback(callback, "❌ Недостаточно прав.")
            return
        except ValueError as exc:
            await _answer_callback(callback, f"⚠️ {exc}")
            return
        except sqlite3.Error:
            debug.exception("Ошибка базы данных в личных уведомлениях")
            await _answer_callback(callback, "❌ Не удалось сохранить изменение.")
            return
        except (OSError, RuntimeError):
            debug.exception("Не удалось сверить задачи с актуальным графиком")
            await _answer_callback(
                callback,
                "❌ Не удалось загрузить актуальный график. Попробуйте позже.",
            )
            return
        await _answer_callback(callback, notice)

    async def drop_screen(
        message: Message, actor_id: int, screen_id: int | None
    ) -> None:
        """Удаляет последний экран; если он же — меню в pending, /start
        не пытается удалить его второй раз."""
        await clean_previous_menu_by_id(
            context.bot, message.chat.id, screen_id, debug
        )
        pending = pending_inputs.get(actor_id)
        if pending is not None and pending.get("menu_message_id") == screen_id:
            pending.pop("menu_message_id", None)

    @admin_router.message(F.text.in_(NAV_TEXTS))
    async def on_nav_button(message: Message) -> None:
        """«↩️ Отмена» — кнопка «⬅️ …» последнего экрана, «🏠 В начало» —
        /start. Срабатывает и на шаге ввода текста."""
        if not message.from_user or message.chat.type != ChatType.PRIVATE:
            return
        actor_id = message.from_user.id
        delete = getattr(message, "delete", None)
        if callable(delete):
            try:
                await delete()
            except TelegramAPIError:
                debug.debug("Не удалось удалить нажатие навигации")
        state = nav_state.get(actor_id) or {}
        back = state.get("back")
        if message.text == NAV_HOME_TEXT or back is None:
            await drop_screen(message, actor_id, state.get("screen"))
            await show_start(message, message.from_user)
            return
        interaction.info("Навигация «Отмена» %s: %s", actor_id, back)
        screen = ScreenMessage(
            message, state.get("screen"), context.bot,
            datetime.now().astimezone(),
        )
        callback = CallbackQuery.model_construct(
            id=NAV_CALLBACK_ID,
            from_user=message.from_user,
            chat_instance=NAV_CALLBACK_ID,
            message=screen,
            data=back,
        )
        state["back"] = None
        try:
            for target_router in (admin_router, router):
                result = await target_router.propagate_event(
                    "callback_query", callback
                )
                if result is not UNHANDLED:
                    break
        except Exception:
            if not screen.sent and state.get("back") is None:
                # Экран не сменился — «Отмена» можно повторить.
                state["back"] = back
            raise
        debug.log(
            TRACE, "Отмена %s: повтор %s, новых экранов: %s", actor_id, back,
            screen.sent,
        )
        if not screen.sent:
            # Кнопка устарела и нового экрана нет — не оставлять пустоту.
            await drop_screen(message, actor_id, screen.message_id)
            await show_start(message, message.from_user)

    @admin_router.message(
        F.text & ~F.text.startswith("/"),
        lambda message: bool(
            message.from_user
            and (
                pending_inputs.get(message.from_user.id) or {}
            ).get("operation") in {"event_note_input", "event_note_schedule_input"}
        ),
    )
    async def on_event_note_text(message: Message) -> None:
        if (
            not message.from_user
            or message.chat.type != ChatType.PRIVATE
            or not message.text
        ):
            return
        actor_id = message.from_user.id
        pending = pending_inputs.get(actor_id)
        registry = service_registry()
        if (
            not pending
            or pending.get("operation") not in {"event_note_input", "event_note_schedule_input"}
            or registry is None
            or not is_service_admin(actor_id, "assembly")
        ):
            pending_inputs.pop(actor_id, None)
            await _send_dialog(
                message, "Этот ввод устарел. Откройте заметки заново.",
                parse_mode=None,
            )
            return
        try:
            if pending["operation"] == "event_note_schedule_input":
                if message.text.strip().lower() == "нет":
                    send_at = None
                else:
                    try:
                        moment = datetime.strptime(message.text.strip(), "%d.%m.%Y %H:%M")
                    except ValueError:
                        raise ValueError("Введите дату и время: ДД.ММ.ГГГГ ЧЧ:ММ.") from None
                    if moment.replace(tzinfo=context.timezone) <= datetime.now(context.timezone):
                        raise ValueError("Время отправки должно быть в будущем.")
                    send_at = moment.isoformat(timespec="minutes")
                registry.set_event_note_send_at(
                    actor_id, pending["event_sunday"], send_at,
                    expected_revision=pending["revision"],
                )
            else:
                registry.save_event_note_draft(
                    actor_id, pending["event_sunday"], message.text,
                    pending.get("targets"), expected_revision=pending["revision"],
                )
        except (ValueError, PermissionError) as exc:
            await _send_dialog(
                message,
                f"❌ {exc}\n\nПопробуйте ещё раз "
                "или нажмите «Отмена».",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text="⬅️ К заметке",
                        callback_data=(
                            f"evn:edit:{pending['token']}:"
                        ),
                    ),
                ]]),
                parse_mode=None,
            )
            return
        except sqlite3.Error:
            debug.exception("Не удалось сохранить черновик заметки")
            await _send_dialog(
                message, "❌ Не удалось сохранить заметку. Попробуйте ещё раз.",
                parse_mode=None,
            )
            return
        await show_event_note_detail(
            message,
            actor_id,
            pending["event_sunday"],
            "Черновик сохранён. Изменения вступят в силу после публикации.",
        )

    @admin_router.message(F.text & ~F.text.startswith("/"))
    async def on_service_parameter(message: Message) -> None:
        if (
            not message.from_user
            or message.chat.type != ChatType.PRIVATE
            or not message.text
        ):
            return
        pending = pending_inputs.get(message.from_user.id)
        if pending is None:
            return
        if pending.get("operation") == "draft_transfer":
            # Only inline choices advance a transfer. Navigation handles cancellation.
            return
        if pending.get("operation") == "service_replace":
            if pending.get("step") == "await_user":
                if message.text in {"⬅️ К дате", "⬅️ К неделе", "⬅️ К периоду"}:
                    await message.answer(
                        "Выбор отменён.", reply_markup=ReplyKeyboardRemove()
                    )
                    await show_replace_week(message, pending)
                elif message.text == "📅 К графику":
                    service_id = pending["service_id"]
                    await clean_and_clear_pending_actor(message.from_user.id)
                    await show_month_graph(message, message.from_user.id, service_id)
                elif message.text == CONTACT_BACK_TEXT:
                    await message.answer(
                        "Выбор отменён.", reply_markup=ReplyKeyboardRemove()
                    )
                    await show_replace_candidates(
                        message, message.from_user.id, pending
                    )
            return
        if pending.get("operation") == "readiness_plan":
            if pending.get("step") in {
                "plan_remove_numbers", "plan_add_numbers",
            }:
                actor_id = message.from_user.id
                numbers = (
                    pending.get("day_assignments", [])
                    if pending["step"] == "plan_remove_numbers"
                    else pending.get("candidate_keys", [])
                )
                try:
                    selected = parse_plan_numbers(
                        message.text, len(numbers)
                    )
                    if not selected:
                        raise ValueError("Укажите хотя бы один номер.")
                except ValueError as exc:
                    await message.answer(str(exc), parse_mode=None)
                    return
                if pending.get("quick"):
                    registry = service_registry()
                    service_id = pending["service_id"]
                    render_token = pending["render_token"]
                    try:
                        async with readiness.service_lock(service_id):
                            if (pending_inputs.get(actor_id) is not pending
                                    or pending.get("render_token") != render_token):
                                raise ValueError("Экран устарел — откройте график заново.")
                            run = registry.get_readiness_run(service_id, pending["month"])
                            plan = registry.get_schedule_plan(service_id, pending["month"])
                            if not plan_current(run, plan) or (
                                schedule_plan.revision(plan) != pending["revision"]
                            ):
                                raise ValueError("График изменился — откройте его заново.")
                            day = pending["day"]
                            if day not in plan["dates"]:
                                raise ValueError("Дата больше не найдена.")
                            chosen = [numbers[index] for index in selected]
                            slots = copy_plan_slots(plan["slots"])
                            if pending["step"] == "plan_remove_numbers":
                                remove_plan_assignments(slots[day], chosen)
                            else:
                                task = pending.get("task")
                                if task not in {item["name"] for item in plan["tasks"]}:
                                    raise ValueError("Задача больше не найдена.")
                                if bulk_busy_people(plan, day, task).intersection(chosen):
                                    raise ValueError("Участник уже назначен на этот день.")
                                slots.setdefault(day, {}).setdefault(task, []).extend(chosen)
                            plan = registry.set_schedule_slots(
                                actor_id, service_id, pending["month"], slots, only_enabled_tasks=True,
                                expected_accounts=pending.get("candidate_accounts"),
                                validate_new_people=True,
                            )
                    except (ValueError, PermissionError) as exc:
                        await message.answer(f"⚠️ {exc}", parse_mode=None)
                        return
                    except sqlite3.Error:
                        debug.exception("Не удалось изменить участников дня")
                        await message.answer(
                            "❌ Не удалось сохранить изменения. Попробуйте позже.",
                            parse_mode=None,
                        )
                        return
                    pending_inputs.pop(actor_id, None)
                    names = {
                        person["key"]: person["name"]
                        for person in registry.readiness_people(service_id)
                    }
                    await show_plan_day(
                        message, actor_id, service_id, plan, plan["dates"].index(day), names,
                    )
                    return
                pending["token"] = secrets.token_urlsafe(5)
                pending["selected"] = selected
                if pending["step"] == "plan_add_numbers":
                    candidates = pending.get("candidate_keys", [])
                    pending["selected_keys"] = [
                        candidates[index]
                        for index in selected
                        if 0 <= index < len(candidates)
                    ]
                else:
                    pending["selected_keys"] = []
                run, plan = await load_plan(
                    pending["service_id"], pending["month"]
                )
                if pending_inputs.get(actor_id) is not pending:
                    return
                task_index = next(
                    (index for index, item in enumerate((plan or {}).get("tasks", []))
                     if item["name"] == pending.get("task")),
                    None,
                )
                if (
                    not plan_current(run, plan)
                    or schedule_plan.revision(plan) != pending.get("revision")
                    or pending.get("day") not in plan["dates"]
                    or (
                        pending.get("stage") == "add"
                        and task_index is None
                    )
                ):
                    pending_inputs.pop(actor_id, None)
                    await message.answer(
                        "⚠️ График изменился — откройте его заново.",
                        parse_mode=None,
                    )
                    return
                service = service_registry().get_service(pending["service_id"])
                if service is None:
                    pending_inputs.pop(actor_id, None)
                    await message.answer("Служение не найдено.", parse_mode=None)
                    return
                await show_plan_bulk_editor(
                    message, actor_id, service, run, plan,
                    plan["dates"].index(pending["day"]), task_index,
                    pending=pending,
                )
                return
            if pending.get("step") == "plan_user":
                if message.text == CONTACT_BACK_TEXT:
                    if pending.get("bulk_editor"):
                        run, plan = await load_plan(
                            pending["service_id"], pending["month"]
                        )
                        if pending_inputs.get(message.from_user.id) is not pending:
                            return
                        task_index = next(
                            (
                                index for index, item in enumerate(
                                    (plan or {}).get("tasks", [])
                                )
                                if item["name"] == pending.get("task")
                            ),
                            None,
                        )
                        if (
                            not plan_current(run, plan)
                            or schedule_plan.revision(plan)
                            != pending.get("revision")
                            or pending.get("day") not in plan["dates"]
                            or task_index is None
                        ):
                            pending_inputs.pop(message.from_user.id, None)
                            await _send_dialog(
                                message,
                                "⚠️ График изменился — черновик устарел. "
                                "Откройте редактирование заново.",
                                reply_markup=ReplyKeyboardRemove(),
                                parse_mode=None,
                            )
                            return
                        service = service_registry().get_service(
                            pending["service_id"]
                        )
                        if service is None:
                            pending_inputs.pop(message.from_user.id, None)
                            await _send_dialog(
                                message, "Служение больше не найдено.",
                                reply_markup=ReplyKeyboardRemove(),
                                parse_mode=None,
                            )
                            return
                        pending["step"] = "readiness_plan"
                        await show_plan_bulk_editor(
                            message,
                            message.from_user.id,
                            service,
                            run,
                            plan,
                            plan["dates"].index(pending["day"]),
                            task_index,
                            pending=pending,
                        )
                    else:
                        pending["step"] = "readiness_plan"
                        await reshow_plan_slot(message, message.from_user.id)
                else:
                    await message.answer(
                        "Выберите пользователя кнопкой внизу или нажмите "
                        f"«{CONTACT_BACK_TEXT}».", parse_mode=None,
                    )
            else:
                await message.answer(
                    "Выберите действие кнопками меню.", parse_mode=None
                )
            return
        if pending.get("operation") == "my_notifications_input":
            registry = service_registry()
            if registry is None:
                await _send_dialog(
                    message, "Реестр настроек служений недоступен.",
                    parse_mode=None,
                )
                return
            input_state = pending.get("input", {})
            actor_id = message.from_user.id
            try:
                kind = input_state.get("type")
                service_id = input_state.get("service_id")
                if kind == "rule_text":
                    rule = personal_rule(
                        registry, actor_id, service_id,
                        input_state["schedule_id"],
                    )
                    if rule["origin"] != "user":
                        raise ValueError("Напоминание админа можно только выключить.")
                    registry.update_schedule(rule["id"], body=message.text.strip())
                else:
                    fields = message.text.strip().split()
                    if (
                        len(fields) != 2
                        or not fields[0].isdigit()
                        or not re.fullmatch(
                            r"(?:[01]\d|2[0-3]):[0-5]\d", fields[1]
                        )
                    ):
                        raise ValueError(
                            "Введите количество дней и время HH:MM, например: 2 18:30."
                        )
                    days, time_text = int(fields[0]), fields[1]
                    if kind == "add_time_input":
                        rule = await add_own_personal_rule(
                            registry, actor_id, service_id,
                            input_state["task"], days, time_text, pending,
                        )
                        pending["levels"] = [
                            level for level in pending["levels"]
                            if level["name"] not in {"add_task", "add_time"}
                        ]
                        push_personal_level(pending, {
                            "name": "rule", "service_id": service_id,
                            "schedule_id": rule["id"],
                        })
                    elif kind == "month_time_input":
                        registry.set_month_summary(
                            actor_id, enabled=True, days=days, time=time_text
                        )
                    elif kind == "rule_time":
                        rule = personal_rule(
                            registry, actor_id, service_id,
                            input_state["schedule_id"],
                        )
                        if rule["origin"] != "user":
                            raise ValueError(
                                "Напоминание админа можно только выключить."
                            )
                        registry.update_schedule(rule["id"], days, time_text)
                    else:
                        raise ValueError("Ввод устарел. Откройте /my_notifications.")
                pending["operation"] = "my_notifications"
                pending.pop("input", None)
                await render_current_personal_level(
                    message, message.from_user.id, pending
                )
            except ValueError as exc:
                await _send_dialog(message, f"⚠️ {exc}", parse_mode=None)
            except sqlite3.Error:
                debug.exception("Не удалось сохранить настройки личного уведомления")
                await _send_dialog(
                    message, "❌ Не удалось сохранить настройки. Попробуйте позже.",
                    parse_mode=None,
                )
            except (OSError, RuntimeError):
                debug.exception(
                    "Не удалось сверить задачи с актуальным графиком"
                )
                await _send_dialog(
                    message,
                    "Не удалось сверить задачи с актуальным графиком. "
                    "Попробуйте позже.",
                    parse_mode=None,
                )
            return
        operation = pending["operation"]
        service_id = pending.get("service_id")
        if service_id is None:
            # Меню без текстового ввода (например, «Мои уведомления»).
            await message.answer(
                "Выберите действие кнопками меню.", parse_mode=None
            )
            return
        registry = service_registry()
        if registry is None:
            await clean_previous_menu_by_id(
                context.bot,
                pending.get("menu_chat_id"),
                pending.get("menu_message_id"),
                debug,
            )
            pending_inputs.pop(message.from_user.id, None)
            await _send_dialog(message, "Реестр настроек служений недоступен. Попробуйте позже.",
                parse_mode=None,
            )
            return
        text = message.text.strip()
        if operation == "service_contact" and pending.get("step") == "member_short_name":
            actor_id = message.from_user.id
            card = pending.get("member_card")
            if card is None:
                await _send_dialog(message, "⚠️ Откройте карточку человека заново.")
                return
            try:
                registry.set_service_member_short_name(
                    actor_id, service_id, card["name"], text, expected_membership=card.get("owner", ...),
                )
            except ValueError as exc:
                await show_short_name_input(message, service_id, card, f"⚠️ {exc}")
                return
            except PermissionError as exc:
                await clean_and_clear_pending_actor(actor_id)
                await _send_dialog(message, f"❌ {exc}", parse_mode=None)
                return
            except sqlite3.Error:
                debug.exception("Не удалось сохранить короткое имя")
                await show_short_name_input(
                    message, service_id, card, "❌ Ошибка базы данных. Попробуйте позже.",
                )
                return
            await show_member_card(
                message, actor_id, service_id, card["name"], "✅ Короткое имя сохранено",
            )
            return
        if operation == "schedule_compose":
            actor_id = message.from_user.id
            if pending.get("edit") not in {"note", "title"}:
                return
            month = graph_month(pending["month"])
            if not month or not is_service_admin(actor_id, service_id):
                pending_inputs.pop(actor_id, None)
                await message.answer("⚠️ Откройте график заново и проверьте права.")
                return
            extra = pending["extra"]
            try:
                if not text or "\x00" in text:
                    raise ValueError("Введите непустой текст.")
                if pending["edit"] == "note":
                    if len(text) > 800:
                        raise ValueError("Свой текст не должен превышать 800 символов.")
                    extra = text
                else:
                    kind = pending["kind"]
                    settings = registry.get_readiness_settings(service_id)
                    if settings.get(READINESS_TEXTS[kind][0]) != pending["template"]:
                        raise ValueError("Шаблон изменился. Вернитесь назад и откройте его заново.")
                    save_readiness_text(registry, actor_id, service_id, kind, text)
            except (ValueError, PermissionError) as exc:
                await message.answer(f"⚠️ {exc}", parse_mode=None)
                return
            except sqlite3.Error:
                await message.answer("❌ Не удалось сохранить шаблон. Попробуйте позже.")
                return
            if await clean_and_clear_pending_actor(actor_id, owns_screen=lambda: pending_inputs.get(actor_id) is pending):
                await show_publication_composer(
                    message, actor_id, registry.get_service(service_id), month, extra,
                    retry_mode=pending.get("retry_mode"),
                )
            return
        if operation == "readiness_text":
            kind = pending.get("kind")
            if kind not in READINESS_TEXTS:
                pending_inputs.pop(message.from_user.id, None)
                return
            try:
                save_readiness_text(
                    registry, message.from_user.id, service_id, kind, text
                )
            except PermissionError as exc:
                pending_inputs.pop(message.from_user.id, None)
                await _send_dialog(
                    message, _status_text(str(exc), "❌"), parse_mode=None
                )
                return
            except ValueError as exc:
                await ask_readiness_text(
                    message, message.from_user.id, service_id, kind,
                    _status_text(str(exc), "⚠️"), origin=pending.get("origin"),
                )
                return
            except sqlite3.Error:
                debug.exception("Не удалось сохранить текст опроса готовности")
                await _send_dialog(
                    message, "❌ Не удалось сохранить текст. Попробуйте позже.",
                    parse_mode=None,
                )
                return
            await clean_and_clear_pending_actor(message.from_user.id)
            await show_readiness_text(
                message, service_id, kind, "✅ Текст сохранён", origin=pending.get("origin")
            )
            return
        try:
            if operation == "service_admin_name":
                registry.set_service_admin_display_name(
                    message.from_user.id, service_id, pending["telegram_id"], text,
                )
                await clean_and_clear_pending_actor(message.from_user.id)
                service = registry.get_service(service_id)
                await show_service_setup(
                    message, message.from_user.id, service, "✅ Имя сохранено",
                )
                return
            if operation == "service_tasks":
                if pending.get("step") != "add_task":
                    raise ValueError(
                        "Чтобы добавить задачу, нажмите «➕ Добавить задачу»."
                    )
                registry.add_service_task(message.from_user.id, service_id, text)
                await show_service_tasks(
                    message, message.from_user.id, service_id,
                    f"✅ Задача «{' '.join(text.split())}» добавлена",
                )
                return
            if operation == "service_admin_add":
                if pending.get("step") != "await_user":
                    raise ValueError(
                        "Сначала выберите пользователя или введите "
                        "его Telegram ID."
                    )
                user_id, username = parse_manual_user(text)
                await ask_user_assignment_confirmation(
                    message,
                    message.from_user.id,
                    service_id,
                    operation,
                    user_id,
                    username,
                )
                return
            elif operation == "service_admin_remove":
                registry.remove_service_admin(
                    message.from_user.id, service_id, int(text)
                )
                await sync_app_menu(int(text), removed=True)
                await refresh_user_commands(int(text))
                response = "Администратор служения снят."
            elif operation == "service_chat":
                if text == CONTACT_BACK_TEXT:
                    for request_id, share in list(pending_shares.items()):
                        if share[0] == message.from_user.id:
                            pending_shares.pop(request_id, None)
                    await clean_and_clear_pending_actor(message.from_user.id)
                    service = service_by_id(registry, service_id)
                    await _send_dialog(
                        message, "↩️ Выбор чата отменён.", parse_mode=None,
                        reply_markup=ReplyKeyboardRemove(),
                    )
                    await show_group_chat_settings(message, message.from_user.id, service)
                    return
                parts = text.split()
                if len(parts) != 2 or parts[1] not in {"on", "off"}:
                    raise ValueError(
                        "Введите ID чата и on или off, например: "
                        "-1001234567890 on."
                    )
                chat_id = int(parts[0])
                await require_chat_member(message.from_user.id, chat_id)
                if parts[1] == "off":
                    await ask_service_disable(
                        message, message.from_user.id, service_id, group_chat_id=chat_id,
                    )
                    return
                registry.set_group_chat(
                    message.from_user.id,
                    service_id,
                    chat_id,
                    enabled=True,
                )
                if service_id == "assembly":
                    context.group_chat_id = chat_id
                response = f"Групповой чат и статус служения сохранены.\n\n{_service_topic_hint(service_id)}"
            elif operation == "service_contact":
                step = pending.get("step")
                if text == CONTACT_BACK_TEXT and step in {
                    "await_user", "await_member_name",
                }:
                    await return_to_contact_choices(
                        message, message.from_user.id, "↩️ Возврат к выбору человека."
                    )
                    return
                if step == "await_member_name":
                    name = normalize_member_name(text)
                    await offer_contact_user_selection(
                        message, message.from_user.id, service_id, None, name
                    )
                    return
                if step != "await_user":
                    raise ValueError(
                        "Сначала выберите задачу и ответственного кнопками."
                    )
                task = pending.get("active_task")
                contact_name = pending.get("active_contact_name")
                if not contact_name or (
                    not task and pending.get("contact_mode") != "person"
                ):
                    raise ValueError(
                        "Выбор ответственного устарел. Выберите его заново."
                    )
                user_id, username = parse_manual_user(text, username_only=True)
                if user_id is None:
                    # Бот уже видел этот @username — ID известен.
                    user_id = registry.known_telegram_id(username)
                if user_id is None:
                    await ask_username_binding_confirmation(
                        message, message.from_user.id, service_id, username,
                        task, contact_name,
                    )
                    return
                await ask_user_assignment_confirmation(
                    message,
                    message.from_user.id,
                    service_id,
                    operation,
                    user_id,
                    username,
                    task,
                    contact_name,
                )
                return
            elif operation == "service_notify":
                step = pending["step"]
                if step in GROUP_REMINDER_NEW_STEPS:
                    draft = pending.get("group_reminder_draft")
                    if draft is None:
                        raise ValueError(
                            "Ввод устарел. Нажмите «Добавить напоминание» "
                            "заново."
                        )
                    if step == "group_reminder_new_days":
                        draft["days"] = _parse_reminder_days(text)
                        await ask_new_group_reminder_step(
                            message, pending, "group_reminder_new_time"
                        )
                    elif step == "group_reminder_new_time":
                        draft["time"] = _parse_reminder_time(text)
                        await ask_new_group_reminder_step(
                            message, pending, "group_reminder_new_text"
                        )
                    else:
                        if not text:
                            raise ValueError(
                                "Текст группового напоминания не может быть пустым."
                            )
                        validate_notification_template(
                            text,
                            GROUP_TEMPLATE_FIELDS if draft.get("task")
                            else GENERAL_GROUP_TEMPLATE_FIELDS,
                            "Текст группового напоминания",
                        )
                        draft["body"] = text
                        await finish_new_group_reminder(
                            message, message.from_user.id, service_id
                        )
                    return
                if step == "group_reminder_period_input":
                    input_info = pending.get("group_reminder_input")
                    if input_info is None:
                        raise ValueError(
                            "Ввод устарел. Откройте напоминание заново."
                        )
                    active_from, active_until = _parse_period(text)
                    reminder = registry.get_group_reminder(
                        input_info["reminder_id"],
                    )
                    if reminder is None:
                        raise ValueError(
                            "Групповое напоминание больше не существует."
                        )
                    offsets = reminder_period_offsets(
                        registry, reminder, active_from, active_until,
                    )
                    registry.set_group_reminder_period(
                        message.from_user.id, input_info["reminder_id"],
                        active_from, active_until,
                        today=datetime.now(context.timezone).date(),
                        period_end_offset=offsets[1],
                    )
                    pending.pop("group_reminder_input", None)
                    refresh = getattr(
                        context, "refresh_service_reminder_jobs", None
                    )
                    if callable(refresh):
                        await refresh()
                    await enter_group_reminder_card(
                        message, message.from_user.id, service_id,
                        input_info["reminder_id"],
                    )
                    return
                if step in {
                    "group_reminder_days",
                    "group_reminder_time",
                    "group_reminder_text",
                }:
                    input_info = pending.get("group_reminder_input")
                    if input_info is None:
                        raise ValueError(
                            "Ввод устарел. Откройте напоминание заново."
                        )
                    reminder = registry.get_group_reminder(
                        input_info["reminder_id"]
                    )
                    if (
                        reminder is None
                        or reminder["service_id"] != service_id
                    ):
                        raise ValueError(
                            "Групповое напоминание больше не существует."
                        )
                    changes = {}
                    if step == "group_reminder_days":
                        changes["days"] = _parse_reminder_days(text)
                    elif step == "group_reminder_time":
                        changes["time"] = _parse_reminder_time(text)
                    else:
                        if not text:
                            raise ValueError(
                                "Текст группового напоминания не может быть пустым."
                            )
                        validate_notification_template(
                            text,
                            (
                                GROUP_TEMPLATE_FIELDS
                                if reminder.get("task")
                                else GENERAL_GROUP_TEMPLATE_FIELDS
                            ),
                            "Текст группового напоминания",
                        )
                        changes["body"] = text
                    try:
                        registry.update_group_reminder(
                            message.from_user.id,
                            input_info["reminder_id"],
                            **changes,
                        )
                    except ValueError as exc:
                        if (
                            "уже задано" not in str(exc)
                            or "days" not in changes
                            and "time" not in changes
                        ):
                            raise
                        updated_days = changes.get(
                            "days", reminder["reminder_days"]
                        )
                        updated_time = changes.get(
                            "time", reminder["reminder_time"]
                        )
                        target = (
                            enabled_group_reminder_at(
                                registry,
                                service_id,
                                updated_days,
                                updated_time,
                                excluding_id=reminder["id"],
                                task=reminder.get("task"),
                                period=reminder,
                            )
                            if reminder["enabled"]
                            else None
                        )
                        if target is None:
                            # Совпадение с выключенным напоминанием (или
                            # изменение выключенного) не даёт двойной отправки.
                            registry.update_group_reminder(
                                message.from_user.id,
                                input_info["reminder_id"],
                                allow_duplicate=True,
                                **changes,
                            )
                        else:
                            pending.pop("group_reminder_input", None)
                            await offer_group_reminder_merge(
                                message,
                                message.from_user.id,
                                service_id,
                                target,
                                days=updated_days,
                                time=updated_time,
                                body=reminder["body"],
                                source_id=reminder["id"],
                                source_slot=(
                                    reminder["reminder_days"],
                                    reminder["reminder_time"],
                                ),
                                period=reminder,
                            )
                            return
                    has_schedule_change = bool(
                        {"days", "time"} & changes.keys()
                    )
                    pending.pop("group_reminder_input", None)
                    pending["step"] = "group_reminder_card"
                    if has_schedule_change:
                        refresh = getattr(
                            context, "refresh_service_reminder_jobs", None
                        )
                        if callable(refresh):
                            await refresh()
                    await enter_group_reminder_card(
                        message,
                        message.from_user.id,
                        service_id,
                        input_info["reminder_id"],
                    )
                    return
                if step == "group_default_text":
                    if not text:
                        raise ValueError(
                            "Шаблон группового уведомления не может быть пустым."
                        )
                    validate_notification_template(
                        text,
                        GENERAL_GROUP_TEMPLATE_FIELDS,
                        "Шаблон группового уведомления",
                    )
                    pending["group_template"] = text
                    pending["step"] = "default_template"
                    await enter_default_template(
                        message, message.from_user.id, service_id
                    )
                    return
                if step == "admin_report_text":
                    if not text:
                        raise ValueError(
                            "Шаблон отчёта админам не может быть пустым."
                        )
                    validate_notification_template(
                        text, ADMIN_REPORT_FIELDS, "Шаблон отчёта админам"
                    )
                    pending["admin_report_template"] = text
                    pending["admin_report_template_edited"] = True
                    await enter_admin_report_template(
                        message, message.from_user.id, service_id
                    )
                    return
                if step == "days":
                    try:
                        days = int(text)
                    except ValueError as exc:
                        raise ValueError(
                            "Введите целое число от 0 до 6."
                        ) from exc
                    if not 0 <= days <= 6:
                        raise ValueError("Число дней должно быть от 0 до 6.")
                    pending["reminder_days"] = days
                    pending["step"] = "menu"
                    await show_notification_settings_menu(
                        message, message.from_user.id, service_id
                    )
                    return
                if step == "reminder_days":
                    try:
                        days = int(text)
                    except ValueError as exc:
                        raise ValueError(
                            "Введите целое число от 0 до 6."
                        ) from exc
                    if not 0 <= days <= 6:
                        raise ValueError("Число дней должно быть от 0 до 6.")
                    reminder = next(
                        (
                            item for item in pending["reminders"]
                            if item.get("id")
                            == pending.get("active_reminder_id")
                            or item.get("draft_id")
                            == pending.get("active_reminder_id")
                        ),
                        None,
                    )
                    if reminder is None:
                        raise ValueError(
                            "Выбранное уведомление устарело. Откройте список заново."
                        )
                    reminder["reminder_days"] = days
                    if pending.get("reminder_operation") == "add":
                        pending["step"] = "reminder_time"
                        await _send_dialog(message, "Введите локальное время отправки в формате HH:MM, "
                            "например 09:00.",
                            reply_markup=notification_edit_controls(
                                service_id, pending["session_id"]
                            ),
                            parse_mode=None,
                        )
                    else:
                        pending.pop("active_reminder_original", None)
                        pending.pop("active_reminder_id", None)
                        pending.pop("reminder_operation", None)
                        pending["step"] = "menu"
                        await show_reminder_rules_menu(
                            message, message.from_user.id, service_id
                        )
                    return
                if step == "time":
                    if (
                        len(text) != 5
                        or text[2] != ":"
                        or not text[:2].isdigit()
                        or not text[3:].isdigit()
                        or not 0 <= int(text[:2]) <= 23
                        or not 0 <= int(text[3:]) <= 59
                    ):
                        raise ValueError(
                            "Укажите время в формате HH:MM, например 17:15."
                        )
                    pending["reminder_time"] = text
                    pending["step"] = "menu"
                    await show_notification_settings_menu(
                        message, message.from_user.id, service_id
                    )
                    return
                if step == "reminder_time":
                    if (
                        len(text) != 5
                        or text[2] != ":"
                        or not text[:2].isdigit()
                        or not text[3:].isdigit()
                        or not 0 <= int(text[:2]) <= 23
                        or not 0 <= int(text[3:]) <= 59
                    ):
                        raise ValueError(
                            "Укажите время в формате HH:MM, например 09:00."
                        )
                    reminder = next(
                        (
                            item for item in pending["reminders"]
                            if item.get("id")
                            == pending.get("active_reminder_id")
                            or item.get("draft_id")
                            == pending.get("active_reminder_id")
                        ),
                        None,
                    )
                    if reminder is None:
                        raise ValueError(
                            "Выбранное уведомление устарело. Откройте список заново."
                        )
                    reminder["reminder_time"] = text
                    reminder["complete"] = True
                    pending.pop("active_reminder_original", None)
                    pending.pop("active_reminder_id", None)
                    pending["reminder_operation"] = None
                    pending["step"] = "menu"
                    await show_reminder_rules_menu(
                        message, message.from_user.id, service_id
                    )
                    return
                if step == "group_template":
                    if not text:
                        raise ValueError("Текст для группы не может быть пустым.")
                    validate_notification_template(
                        text,
                        GENERAL_GROUP_TEMPLATE_FIELDS,
                        "Шаблон группового уведомления",
                    )
                    pending["group_template"] = text
                    pending["step"] = "menu"
                    await show_notification_settings_menu(
                        message, message.from_user.id, service_id
                    )
                    return
                if step == "notify_template":
                    if not text:
                        raise ValueError(
                            "Текст индивидуального напоминания не может быть пустым."
                        )
                    active_task = pending.get("active_task")
                    if not active_task:
                        raise ValueError(
                            "Выбор задачи устарел. Запустите /service_notify заново."
                        )
                    validate_notification_template(
                        text,
                        PERSONAL_TEMPLATE_FIELDS,
                        f"Личный шаблон для задачи «{active_task}»",
                    )
                    pending["personal_templates"][active_task] = text
                    pending.pop("active_task", None)
                    pending["step"] = "menu"
                    await show_notification_settings_menu(
                        message, message.from_user.id, service_id
                    )
                    return
                raise ValueError("Шаг настройки устарел. Запустите команду заново.")
            else:
                await clean_previous_menu_by_id(
                    context.bot,
                    pending.get("menu_chat_id"),
                    pending.get("menu_message_id"),
                    debug,
                )
                pending_inputs.pop(message.from_user.id, None)
                return
        except (PermissionError, ValueError) as exc:
            await _send_dialog(message, _status_text(str(exc), "❌"), parse_mode=None)
            return
        except sqlite3.Error:
            debug.exception("Ошибка сохранения настроек служения")
            await _send_dialog(message, "Не удалось сохранить настройки из-за ошибки базы данных.",
                parse_mode=None,
            )
            return
        except (OSError, RuntimeError):
            debug.exception("Не удалось обновить расписание уведомлений")
            await _send_dialog(
                message,
                "Не удалось обновить расписание уведомлений. "
                "Изменение сохранено; попробуйте позже.",
                parse_mode=None,
            )
            return

        await clean_previous_menu_by_id(
            context.bot,
            pending.get("menu_chat_id"),
            pending.get("menu_message_id"),
            debug,
        )
        pending_inputs.pop(message.from_user.id, None)
        await _send_dialog(
            message,
            _status_text(response, "✅"),
            reply_markup=service_result_keyboard(
                service_id,
                delivery_check=operation == "service_chat"
                and can_check_delivery(message.from_user.id, service_id),
            ),
            parse_mode=None,
        )

    @admin_router.message(Command("service_sync"))
    async def on_service_sync(message: Message) -> None:
        if not message.from_user or message.chat.type != ChatType.PRIVATE:
            return
        await clean_and_clear_pending_actor(message.from_user.id)
        payload = (message.text or "").partition(" ")[2].strip()
        if payload:
            await _send_dialog(message, "Служение нужно выбрать кнопкой. Используйте /service_sync "
                "без параметров.",
                parse_mode=None,
            )
            return
        await request_service_input(message, "service_sync")

    async def execute_test_notification(
        message: Message, service: dict, action: str, actor_id: int
    ) -> None:
        if action == "group":
            group_chat_id = service["group_chat_id"]
            if group_chat_id is None:
                await _send_dialog(message, "Для этого служения не настроен групповой чат.",
                    reply_markup=test_result_keyboard(service["id"]),
                    parse_mode=None,
                )
                return
            try:
                await send_to_service_group(
                    context.bot.send_message,
                    group_chat_id,
                    f"🔧 ТЕСТ службы «{service['name']}»: проверка доставки. "
                    "Обычная рассылка не запускалась.",
                    service,
                    registry=service_registry(),
                    logger=debug,
                    parse_mode=None,
                )
            except TelegramAPIError as exc:
                debug.exception("Тестовая отправка в группу не удалась")
                await _send_dialog(message, f"Не удалось отправить тест в группу: {type(exc).__name__}.",
                    reply_markup=test_result_keyboard(service["id"]),
                    parse_mode=None,
                )
            else:
                await _send_dialog(message, f"Тестовое сообщение службы «{service['name']}» отправлено "
                    "в настроенную группу. Рассылка участникам не запускалась.",
                    reply_markup=test_result_keyboard(service["id"]),
                    parse_mode=None,
                )
            return

        prepare_previews = getattr(
            context, "prepare_service_test_previews", None
        )
        if not callable(prepare_previews):
            await _send_dialog(message, "Предпросмотр сообщений для служений недоступен.",
                reply_markup=test_result_keyboard(service["id"]),
                parse_mode=None,
            )
            return
        try:
            previews = await prepare_previews(service["id"])
        except (
            AttributeError,
            IndexError,
            KeyError,
            OSError,
            PermissionError,
            RuntimeError,
            sqlite3.Error,
            TypeError,
            ValueError,
        ) as exc:
            debug.exception(
                "Не удалось подготовить предпросмотр службы %s",
                service["id"],
            )
            await _send_dialog(message, f"Не удалось подготовить предпросмотр: {type(exc).__name__}.",
                reply_markup=test_result_keyboard(service["id"]),
                parse_mode=None,
            )
            return

        output = [
            f"👁 Предпросмотр службы «{service['name']}» "
            f"на {previews['sunday_date']:%d.%m.%Y}:",
            "",
            previews["group_text"],
        ]
        output.extend(
            f"\nЛичное сообщение для {item['name']} "
            f"(задача «{item['task']}»):\n{item['text']}"
            for item in previews["personal_messages"]
        )
        if previews["issues"]:
            output.extend(("", "Замечания:", *previews["issues"]))
        for chunk in _telegram_text_chunks(plain_text("\n".join(output))):
            try:
                await context.bot.send_message(
                    actor_id, chunk, parse_mode=None
                )
            except TelegramAPIError:
                debug.exception(
                    "Не удалось отправить администратору предпросмотр службы %s",
                    service["id"],
                )
                await _send_dialog(message, "Не удалось доставить администратору полный предпросмотр.",
                    reply_markup=test_result_keyboard(service["id"]),
                    parse_mode=None,
                )
                return
        await _send_dialog(message, "Предпросмотр выбранной службы отправлен вам в личные сообщения. "
            "Сообщения в группу и участникам не отправлялись.",
            reply_markup=test_result_keyboard(service["id"]),
            parse_mode=None,
        )

    @router.message(Command("test_notify"))
    async def on_test_notify(message: Message) -> None:
        if not message.from_user or message.from_user.id != context.admin_id:
            return
        if message.chat.type != ChatType.PRIVATE:
            return
        await open_test_notify(message, message.from_user.id)

    async def open_test_notify(message: Message, actor_id: int) -> None:
        await clean_and_clear_pending_actor(actor_id)
        registry = service_registry()
        if registry is None:
            await _send_dialog(message, "Реестр служений недоступен; нельзя выбрать чат проверки.",
                parse_mode=None,
            )
            return
        try:
            services = registry.list_services()
        except sqlite3.Error:
            debug.exception("Не удалось загрузить служения для теста доставки")
            await _send_dialog(message, "Не удалось прочитать список служений.", parse_mode=None
            )
            return
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=service_label(service),
                        callback_data=f"service:test_notify:{service['id']}",
                    )
                ]
                for service in services
            ]
        )
        await _send_dialog(message, "🧪 Сначала выберите служение, затем — вид проверки.",
            reply_markup=keyboard,
            parse_mode=None,
        )

    @router.callback_query(F.data.startswith("test_action:"))
    async def on_test_notify_action(callback: CallbackQuery) -> None:
        if (
            not callback.from_user
            or not callback.message
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await _answer_callback(callback,)
            return
        parts = callback.data.split(":", 2)
        if len(parts) != 3:
            await _answer_callback(callback, "⚠️ Кнопка устарела.")
            return
        _, action, service_id = parts
        if not is_service_admin(callback.from_user.id, service_id):
            await _answer_callback(
                callback,
                "❌ Проверка доставки доступна только администратору "
                "этого служения.",
            )
            return
        await clean_previous_menu(callback.message, debug)
        registry = service_registry()
        if registry is None:
            await _answer_callback(callback,"❌ Реестр служений недоступен.")
            return
        try:
            service = service_by_id(registry, service_id)
            if service is None:
                raise ValueError("Служение не найдено.")
            if action not in {"group", "preview"}:
                raise ValueError("Неизвестный вид проверки.")
            await execute_test_notification(
                callback.message, service, action, callback.from_user.id
            )
        except (ValueError, sqlite3.Error) as exc:
            await _send_dialog(callback.message, _status_text(str(exc), "❌"), parse_mode=None
            )
        await _answer_callback(callback,)

    @router.callback_query(F.data.startswith(f"{CONFIRM_PREFIX}:"))
    async def on_confirm(cb: CallbackQuery) -> None:  # noqa: D401
        parts = cb.data.split(":", 2)
        if len(parts) != 3:
            await _answer_callback(cb,"❌ Некорректные данные кнопки")
            return
        _, sunday_iso, role = parts
        state = context.state_cache.state
        participant = (
            state.get("participants", {}).get(role)
            if state and state.get("sunday_date") == sunday_iso
            else None
        )
        if not participant or participant.get("tg_id") != cb.from_user.id:
            await _confirm_locked(cb, context, sunday_iso, role, interaction, debug)
            return

        locks = getattr(context, "confirmation_locks", None)
        if locks is None:
            locks = {}
            context.confirmation_locks = locks
        for key in tuple(locks):
            if key[0] != sunday_iso and not locks[key].locked():
                del locks[key]
        lock = locks.setdefault((sunday_iso, role), asyncio.Lock())
        async with lock:
            await _confirm_locked(cb, context, sunday_iso, role, interaction, debug)

    async def scheduled_name(
        registry: Any, service_id: str, event_date, task: str, telegram_id: int
    ) -> tuple[bool, str | None]:
        """(стоит ли человек в задаче на дату, его имя в графике).

        График с заменами. Без данных графика проверить нельзя — ответ
        принимается, имя берётся из контакта."""
        try:
            names = await task_names_on_date(service_id, event_date, task)
        except Exception:  # noqa: BLE001
            debug.exception("Не удалось загрузить график для проверки ответа")
            return True, None
        if not names:
            return True, None
        try:
            name = registry.contact_name_among(
                service_id, task, names, telegram_id, event_date=event_date.isoformat(),
            )
            if name:
                return True, name
            from .personal_delivery import substitute_name_among

            name = substitute_name_among(
                registry, service_id, event_date.isoformat(), task, names, telegram_id,
            )
            return name is not None, name
        except Exception:  # noqa: BLE001
            debug.exception("Не удалось сверить ответ с графиком")
            return False, None

    @router.callback_query(F.data.startswith("pcf:"))
    async def on_personal_answer(cb: CallbackQuery) -> None:
        """«✅ Принял» / «🚫 Не смогу» в личном напоминании (этап 3.2)."""
        if not cb.from_user:
            await _answer_callback(cb, "❌ Не удалось определить пользователя")
            return
        parts = (cb.data or "").split(":")
        registry = service_registry()
        try:
            _, kind, service_id, raw_date, token = parts
            event_date = datetime.strptime(raw_date, "%Y%m%d").date()
            expected_issue_id = int(token[1:], 16) if token.startswith("i") else None
            if kind not in {"c", "d"}:
                raise ValueError(kind)
        except ValueError:
            await _answer_callback(cb, "❌ Некорректные данные кнопки")
            return
        if registry is None:
            await _answer_callback(cb, "❌ Реестр служений недоступен.")
            return
        if event_date < datetime.now(context.timezone).date():
            await _answer_callback(cb, "⚠️ Это напоминание устарело")
            return
        try:
            task = registry.linked_task_by_token(
                service_id, cb.from_user.id, token
            )
        except sqlite3.Error:
            debug.exception("Не удалось найти задачу ответа на напоминание")
            task = None
        if task is None:
            await _answer_callback(cb, "❌ Вы не привязаны к этой задаче")
            return
        assigned, schedule_name = await scheduled_name(
            registry, service_id, event_date, task, cb.from_user.id
        )
        if not assigned:
            await _answer_callback(
                cb, "⚠️ Это напоминание устарело: в графике на эту дату "
                "в задаче уже другой человек."
            )
            return
        status = "confirmed" if kind == "c" else "declined"
        try:
            answers = registry.set_assignment_answer(
                service_id, event_date.isoformat(), task, cb.from_user.id,
                status, name=schedule_name, expected_issue_id=expected_issue_id,
            )
            _, name, _ = answers[0]
            changed = any(item[2] for item in answers)
        except PermissionError:
            await _answer_callback(cb, "❌ Вы не привязаны к этой задаче")
            return
        except (ValueError, sqlite3.Error):
            debug.exception("Не удалось сохранить ответ на напоминание")
            await _answer_callback(
                cb, "❌ Не удалось сохранить ответ. Нажмите кнопку повторно."
            )
            return
        service = registry.get_service(service_id)
        admins_told = None
        if changed and status == "declined" and service:
            try:
                admins_told = 0
                for answered_task, answered_name, answer_changed in answers:
                    if answer_changed:
                        admins_told += await notify_admins_declined(
                            context.bot, registry, service, event_date, answered_task,
                            answered_name, context.admin_id, debug,
                        )
            except Exception:  # noqa: BLE001
                debug.exception("Не удалось сообщить админам об отказе")
                admins_told = 0
            if not admins_told:
                debug.warning(
                    "Об отказе %s по служению %s не узнал ни один админ",
                    task, service_id,
                )
        if status == "confirmed":
            note = "✅ Подтверждено"
        elif admins_told:
            note = "🚫 Вы отметили, что не сможете. Админы служения получили сообщение."
        elif admins_told is None:
            note = "🚫 Вы отметили, что не сможете."
        else:
            note = (
                "🚫 Ответ сохранён, но сообщить админам не удалось — "
                "предупредите их сами."
            )
        if status == "declined" and len(answers) > 1:
            note += "\nТакже снята готовность к обязанности: " + ", ".join(
                item[0] for item in answers[1:]
            ) + ". Администратор должен переназначить её внутри смены."
        await _mark_answered_reminder(cb, note, debug)
        if changed:
            interaction.info(
                "Ответ на напоминание: service=%s task=%s tg_id=%s date=%s "
                "status=%s",
                service_id, task, cb.from_user.id, event_date, status,
            )
            if status == "declined" and service:
                # Сохраняем запрос для админа без публикации личного ответа.
                on_declined = getattr(context, "on_assignment_declined", None)
                if callable(on_declined):
                    try:
                        for answered_task, answered_name, answer_changed in answers:
                            if answer_changed:
                                await on_declined(
                                    service_id, event_date, answered_task, answered_name,
                                    telegram_id=cb.from_user.id,
                                )
                    except Exception:  # noqa: BLE001
                        debug.exception("Не удалось запустить поиск замены")
            for answered_task, _, answer_changed in answers:
                if not answer_changed:
                    continue
                try:
                    await refresh_admin_reports(
                        context.bot, registry, service_id, event_date,
                        context.admin_id, debug, TELEGRAM_TEXT_LIMIT,
                        task=answered_task,
                    )
                except Exception:  # noqa: BLE001
                    debug.exception("Не удалось обновить отчёт админам")
        await _answer_callback(
            cb, "✅ Спасибо!" if status == "confirmed" else "Ответ сохранён"
        )

    @router.callback_query(F.data.startswith("scf:"))
    async def on_service_confirm(cb: CallbackQuery) -> None:
        if not cb.from_user:
            await _answer_callback(cb,"❌ Не удалось определить пользователя")
            return
        parts = cb.data.split(":", 2)
        if len(parts) != 3:
            await _answer_callback(cb,"❌ Некорректные данные кнопки")
            return
        _, event_date, participant_key = parts
        if (
            len(event_date) != 10
            or event_date[4] != "-"
            or event_date[7] != "-"
            or not participant_key.startswith("service_")
        ):
            await _answer_callback(cb,"❌ Некорректные данные кнопки")
            return
        locks = getattr(context, "confirmation_locks", None)
        if locks is None:
            locks = {}
            context.confirmation_locks = locks
        lock_key = (event_date, participant_key)
        lock = locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            await _confirm_locked(
                cb, context, event_date, participant_key, interaction, debug
            )

    dispatcher.include_router(admin_router)
    dispatcher.include_router(router)


async def _mark_answered_reminder(
    cb: CallbackQuery, note: str, debug: logging.Logger
) -> None:
    """Дописывает ответ к личному напоминанию с сохранением оформления и
    убирает кнопки. Если текст уже не помещается — убирает только кнопки."""
    message = cb.message
    if message is None:
        return
    original = getattr(message, "html_text", None) or html.escape(
        getattr(message, "text", None) or ""
    )
    if original:
        text = f"{original}\n\n{html.escape(note)}"
        if len(text) <= TELEGRAM_TEXT_LIMIT:
            try:
                await message.edit_text(text, parse_mode="HTML")
                return
            except Exception:  # noqa: BLE001
                debug.exception("Не удалось отредактировать личное напоминание")
    try:
        await message.edit_reply_markup(reply_markup=None)
    except Exception:  # noqa: BLE001
        debug.exception("Не удалось убрать кнопки личного напоминания")


async def _confirm_locked(
    cb: CallbackQuery,
    context: Any,
    sunday_iso: str,
    role: str,
    interaction: logging.Logger,
    debug: logging.Logger,
) -> None:
    state = context.state_cache.state
    if not state or state.get("sunday_date") != sunday_iso:
        await _answer_callback(cb,"⚠️ Это уведомление устарело")
        return

    participant = state.get("participants", {}).get(role)
    if not participant or participant.get("tg_id") != cb.from_user.id:
        await _answer_callback(cb,"❌ Вы не назначены на эту роль")
        return

    first_confirmation = not participant.get("confirmed")
    if first_confirmation:
        participant["confirmed"] = True
    needs_confirmation_persist = (
        first_confirmation
        or participant.get("confirmation_persisted") is False
    )
    newly_persisted = needs_confirmation_persist
    if needs_confirmation_persist:
        participant.pop("confirmation_persisted", None)
        confirmation_persisted = await _persist_confirmation(context, debug)
        if not confirmation_persisted:
            participant["confirmation_persisted"] = False
            await _answer_callback(cb,
                "❌ Не удалось сохранить подтверждение. "
                "Нажмите кнопку повторно."
            )
            return

    if participant.get("service_id") and participant.get("task"):
        # Кнопка прежнего формата: ответ попадает и в общий учёт (этап 3.2).
        # Запись идемпотентна, поэтому повторное нажатие повторяет её после
        # сбоя.
        registry = getattr(context, "service_registry", None)
        try:
            if registry is not None:
                _, answer_changed = registry.set_confirmation(
                    participant["service_id"], sunday_iso, participant["task"],
                    cb.from_user.id, "confirmed",
                )
                if answer_changed:
                    await refresh_admin_reports(
                        context.bot, registry, participant["service_id"],
                        date.fromisoformat(sunday_iso), context.admin_id,
                        debug, TELEGRAM_TEXT_LIMIT, task=participant["task"],
                    )
        except Exception:  # noqa: BLE001
            debug.exception("Не удалось записать подтверждение в реестр")
    if newly_persisted:
        await _mark_answered_reminder(cb, "✅ Подтверждено", debug)

    group_update_blocked_reason = None
    active_group_chat_id = None
    registry = getattr(context, "service_registry", None)
    if not participant.get("group_update_sent") and registry is not None:
        try:
            assembly = registry.get_service("assembly")
        except sqlite3.Error:
            debug.exception(
                "Не удалось проверить состояние служения «Собрание»"
            )
            group_update_blocked_reason = (
                "не удалось проверить состояние служения"
            )
        else:
            if assembly is None or not assembly["enabled"]:
                group_update_blocked_reason = "служение отключено"
            elif assembly.get("group_chat_id") is None:
                group_update_blocked_reason = "групповой чат не настроен"
            else:
                active_group_chat_id = assembly.get("group_chat_id")

    if not participant.get("group_update_sent") and not group_update_blocked_reason:
        group_chat_id = (
            active_group_chat_id
            if active_group_chat_id is not None
            else participant.get(
                "group_chat_id",
                state.get("group_chat_id", context.group_chat_id),
            )
        )
        participant_service = None
        if registry is not None:
            try:
                participant_service = registry.get_service(
                    participant.get("service_id") or "assembly"
                )
            except Exception:  # noqa: BLE001
                debug.exception("Не удалось прочитать тему чата служения")
        if (
            participant_service is None
            or participant_service.get("group_chat_id") != group_chat_id
        ):
            participant_service = None
        try:
            await send_to_service_group(
                context.bot.send_message,
                group_chat_id,
                f"🔔 Участник {participant['name']} подтвердил "
                f"{'задачу' if participant.get('task') else 'роль'} "
                f"«{participant.get('task', role)}»",
                participant_service,
                registry=registry,
                logger=debug,
                parse_mode=None,
            )
        except Exception:  # noqa: BLE001
            debug.exception("Не удалось отправить апдейт в группу")
        else:
            participant["group_chat_id"] = group_chat_id
            participant["group_update_sent"] = True
            participant["group_update_persisted"] = await _persist_confirmation(
                context, debug
            )
    elif not participant.get("group_update_persisted", True):
        participant["group_update_persisted"] = await _persist_confirmation(
            context, debug
        )

    interaction.info(
        "Подтверждение: role=%s tg_id=%s username=@%s name=%s",
        role, cb.from_user.id, cb.from_user.username, participant["name"],
    )
    if participant.get("group_update_sent") and participant.get(
        "group_update_persisted", True
    ):
        await _answer_callback(cb,
            "✅ Участие подтверждено"
            if newly_persisted
            else "ℹ️ Вы уже подтвердили участие"
        )
    elif participant.get("group_update_sent"):
        await _answer_callback(cb,
            "⚠️ Уведомление отправлено, но состояние не удалось сохранить. "
            "Нажмите кнопку повторно для повтора сохранения."
        )
    elif group_update_blocked_reason:
        await _answer_callback(cb,
            "⚠️ Подтверждение сохранено, но уведомление в группу не отправлено: "
            f"{group_update_blocked_reason}."
        )
    else:
        await _answer_callback(cb,
            "⚠️ Подтверждение сохранено, но уведомление не отправлено. "
            "Нажмите кнопку повторно для повтора."
        )

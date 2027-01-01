"""Persistent configuration for service access and participant contacts."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
from collections import Counter
from collections.abc import Sequence
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path
from string import Formatter
from dataclasses import dataclass, replace
from typing import Callable

from . import registry_relations, reminder_issues
from . import delivery_key_migration, member_key_migration, task_key_migration
from .presentation import apply_replacements, is_replaced, task_assignment_names
from .scheduler import in_reminder_period, periods_overlap, reminder_day_offset
from .secure_fs import open_private_directory
from .services import (
    SERVICES,
    ServiceDefinition,
    ServiceTask,
    normalized_name,
    sort_tasks_for_display,
    split_day_key,
    task_day_key,
)
from .task_rules import (
    AssignmentWarnings, EditorAssignmentWarning, assignment_issues, compatible,
    dependency_fields, dependency_rules, dependent_tasks,
)


@dataclass(frozen=True)
class ScheduleDraftApproval:
    plan: dict
    slot_days: dict
    fixed_days: dict


@dataclass(frozen=True)
class MaxSchedulePublication:
    chat_id: int
    signature: str
    previous_signature: str | None
    assignments: dict
    parts: list[str] | None = None
    replacement: dict | None = None
    image: bytes | None = None
    image_part: int = 0
    note_days: list[str] | None = None


GROUP_TEMPLATE_FIELDS = frozenset(
    {
        "service_name",
        "sunday_date",
        "task_assignments",
        "week_task_assignments",
        "informational_notes",
        "event_notes",
        "task",
        "task_responsibles",
    }
)
# Поля задачи есть только у напоминания задачи (этап 3.1): в общем
# напоминании и шаблоне служения они были бы пустыми.
GENERAL_GROUP_TEMPLATE_FIELDS = GROUP_TEMPLATE_FIELDS - {"task", "task_responsibles"}
PERSONAL_TEMPLATE_FIELDS = frozenset(
    {
        "name", "task", "service_name", "sunday_date", "telegram_id",
        "username", "event_notes",
    }
)
DEFAULT_GROUP_TEMPLATE = (
    "Напоминание о служении «{service_name}» в воскресенье "
    "{sunday_date}:\n{task_assignments}"
)
ADMIN_REPORT_FIELDS = frozenset(
    {
        "service_name",
        "sunday_date",
        "task_assignments",
        "delivery_status",
        "confirmation_status",
    }
)
DEFAULT_ADMIN_REPORT_TEMPLATE = (
    "📋 Отчёт · {service_name} · {sunday_date}\n\n"
    "{task_assignments}\n\n"
    "📨 Личные уведомления:\n{delivery_status}\n\n"
    "✅ Подтверждения:\n{confirmation_status}"
)
# Опрос готовности (этап 5): вступление к опросу в чате служения и личное
# напоминание не ответившим; NULL в настройках — встроенный текст.
READINESS_INTRO_FIELDS = frozenset({"service_name", "month", "deadline", "people"})
READINESS_REMINDER_FIELDS = frozenset({"service_name", "month", "deadline"})
DEFAULT_READINESS_INTRO = (
    "🗳 График {service_name} на {month}\n"
    "Отметь даты, когда можешь служить. Ответ можно менять "
    "до {deadline}.\n"
    "Постараемся составить график, удобный для всех. Спасибо за твое "
    "служение в церкви! ❤️\n"
    "👥 {people}"
)
DEFAULT_READINESS_RANGE_INTRO = (
    "График уборки на {month}\n"
    "Отметьте подходящие дни."
)
# Встроенное вступление режима «Наоборот»: отмечают даты, когда НЕ могут.
DEFAULT_READINESS_INTRO_REVERSE = (
    "🗳 График {service_name} на {month}\n"
    "Отметь даты, когда НЕ можешь служить. Ответ можно менять "
    "до {deadline}.\n"
    "Постараемся составить график, удобный для всех. Спасибо за твое "
    "служение в церкви! ❤️\n"
    "👥 {people}"
)
READINESS_CLOSED_FIELDS = frozenset({"service_name", "month"})
# Вопрос Telegram-опроса над вариантами (до 300 символов).
READINESS_QUESTION_FIELDS = frozenset({"service_name", "month", "month_in"})
DEFAULT_READINESS_QUESTION = "Когда можешь служить в {month_in}?"
DEFAULT_READINESS_QUESTION_REVERSE = "Когда НЕ можешь служить в {month_in}?"
DEFAULT_READINESS_RANGE_QUESTION = "Выбери дни уборки в офисе"
DEFAULT_READINESS_CLOSED = (
    "🗳 Опрос «График {service_name} на {month}» завершён. Спасибо всем, "
    "кто ответил! ❤️ График появится вскоре."
)
DEFAULT_READINESS_REMINDER = (
    "🗳 {service_name} · график на {month}\n"
    "Ты ещё не ответил(а) на опрос по служению на {month}. Опрос в чате "
    "служения открыт до {deadline}."
)
# Общее напоминание в чат служения (ответом на опрос), без имён.
DEFAULT_READINESS_CHAT_REMINDER = (
    "🔔 {service_name}: опрос о графике на {month} открыт до {deadline}.\n"
    "Кто ещё не отметил даты — проголосуй, пожалуйста, в опросе "
    "выше 🙏"
)
# Заголовки графика в чате служения: при первой публикации и при
# обновлении — каждый своим текстом (слова не «зашиты»).
PLAN_TITLE_FIELDS = frozenset({"service_name", "month"})
DEFAULT_PLAN_TITLE = "📅 График {service_name} на {month} утверждён"
DEFAULT_PLAN_UPDATE_TITLE = "📅 График {service_name} на {month} обновлён"
# Ключ экрана → поле настройки, встроенный текст, подстановки, лимит, название.
READINESS_TEMPLATES = {
    "intro": ("intro_template", DEFAULT_READINESS_INTRO, READINESS_INTRO_FIELDS, 1500, "Текст опроса"),
    "q": ("question_template", DEFAULT_READINESS_QUESTION, READINESS_QUESTION_FIELDS, 300, "Вопрос опроса"),
    "rem": ("reminder_template", DEFAULT_READINESS_REMINDER, READINESS_REMINDER_FIELDS, 1500, "Текст напоминания"),
    "chat": ("chat_reminder_template", DEFAULT_READINESS_CHAT_REMINDER, READINESS_REMINDER_FIELDS,
             1500, "Напоминание в чат"),
    "done": ("closed_template", DEFAULT_READINESS_CLOSED, READINESS_CLOSED_FIELDS, 1500, "Текст завершения"),
    "pub": ("plan_title_template", DEFAULT_PLAN_TITLE, PLAN_TITLE_FIELDS, 1500, "Заголовок графика"),
    "pubupd": ("plan_update_template", DEFAULT_PLAN_UPDATE_TITLE, PLAN_TITLE_FIELDS, 1500, "Заголовок обновления"),
}
# Короткие фразы, которые видят участники (раздел «📝 Тексты» → «🔤 Фразы»):
# имя → (встроенный текст, поля, лимит длины, название).
READINESS_PHRASES = {
    "changes": ("Изменения:", frozenset(), 100,
                "Заголовок списка изменений в обновлённом графике"),
    "empty": ("—", frozenset(), 50, "Задача без людей в графике"),
    "nobody": ("никого", frozenset(), 50,
               "«Никого» в строке изменения («звук: Анна → никого»)"),
    "usual_day": ("день как обычно", frozenset(), 100,
                  "Отменён разовый день человека (в изменениях)"),
    "days_changed": ("• Изменены дни служения", frozenset(), 200,
                     "Строка изменений, когда изменилось окно дней"),
    "cant": ("❌ Не смогу в этом месяце", frozenset(), 100,
             "Последний вариант в опросе"),
    "own_days": ("📅 Свой день:", frozenset(), 100,
                 "Начало сноски под текстом опроса"),
    "free_days": (
        "📣 Ещё не заняты дни: {days}. Пересмотрите, пожалуйста, свой "
        "выбор — может быть, получится в один из них.",
        frozenset({"days"}), 300,
        "Напоминание в чат о незанятых днях (ответили ⅔)",
    ),
    "free_days_vote": ("Кто ещё не отметился — отметьтесь в опросе.",
                       frozenset(), 200,
                       "Добавка к нему, если есть не ответившие"),
}
# Шаблон по умолчанию для напоминания одной задачи (этап 3.1).
DEFAULT_TASK_TEMPLATE = (
    "Напоминание о служении «{service_name}» в воскресенье {sunday_date}.\n"
    "{task}: {task_responsibles}"
)
_UNSET = object()
# An unbound participant (None) is a real snapshot, unlike a command without a preview.
NO_REPLACEMENT_PREVIEW = object()
# Напоминание служения и свой день его задачи (task_day: спевка — вс −4;
# NULL — отсчёт от воскресенья).
_GROUP_REMINDER_COLUMNS = (
    "g.id, g.service_id, g.body, g.reminder_days, g.reminder_time, "
    "g.enabled, g.created_at, g.task, g.active_from, g.active_until, "
    "g.ttl_hours, t.day_offset AS task_day"
)
# Своих личных напоминаний человека в одном служении.
USER_REMINDERS_PER_SERVICE = 10
USER_REMINDER_BODY_LIMIT = 3000
SHORT_NAME_LIMIT = 32


def task_token(task: str) -> str:
    """Короткий устойчивый идентификатор задачи для callback_data.

    Позиции задач перенумеровываются, а название может не поместиться в
    64 байта, поэтому в кнопку кладём хэш названия.
    """
    return hashlib.sha1(task.encode("utf-8")).hexdigest()[:10]


def validate_notification_template(
    template: str,
    allowed_fields: frozenset[str],
    label: str,
) -> None:
    from .assignment_fields import assignment_reference

    from .reminder_links import compile_links
    compile_links(template)
    allowed = ", ".join(sorted(f"{{{field}}}" for field in allowed_fields))
    if "\x00" in template:
        raise ValueError(f"{label}: текст содержит недопустимые символы.")
    try:
        for _, field_name, format_spec, conversion in Formatter().parse(template):
            if field_name is None:
                continue
            reference = (
                "week_task_assignments" in allowed_fields
                and assignment_reference(field_name) is not None
            )
            if field_name not in allowed_fields and not reference:
                raise ValueError(
                    f"{label}: поле {{{field_name}}} не поддерживается. "
                    f"Доступны: {allowed}."
                )
            if format_spec or conversion:
                raise ValueError(
                    f"{label}: для шаблонов разрешены только простые "
                    f"поля без форматирования. Доступны: {allowed}."
                )
    except ValueError as exc:
        if str(exc).startswith(f"{label}:"):
            raise
        raise ValueError(f"{label}: некорректный синтаксис шаблона.") from exc


def plan_target_thread(plan: dict) -> int | None:
    """Выбранная тема публикации графика; записи без неё — фактическая."""
    target = plan.get("target_thread_id")
    return target if target is not None else plan.get("thread_id")


def schedule_publications(plan: dict) -> dict[str, dict]:
    """Return publication references keyed by format, including legacy rows."""
    publications = {}
    if plan.get("message_ids") and plan.get("chat_id") is not None:
        publications[plan.get("publication_format", "text")] = {
            "message_ids": plan["message_ids"],
            "chat_id": plan["chat_id"],
            "thread_id": plan.get("thread_id"),
            "target_thread_id": plan.get("target_thread_id"),
        }
    if additional := plan.get("additional_publication"):
        publications[additional["format"]] = additional
    return publications


class MaxScheduleNeedsRepublish(ValueError):
    """An explicit publication is needed before sending further replacements."""


class ReplacementResolutionError(ValueError):
    """Невозможно безопасно сопоставить замену с утверждённым графиком."""


_REPLACEMENT_NAME_CONFLICT = (
    "На эту задачу уже назначен другой человек с таким именем. Уточните имя в составе."
)


class StaleReplacementRequest(ValueError):
    """Запрос замены создан до изменения потенциально связанного графика."""


class StaleDraftRefresh(ValueError):
    """График изменился после начала автоматического расчёта."""


class StaleTogetherConfirmation(ValueError):
    """Связанные назначения изменились после предпросмотра подтверждения."""


class _RegistryConnection(sqlite3.Connection):
    recalculated_draft = None
    audit_actor = None
    audit_action = None
    projected = False


class ServiceRegistry:
    def __init__(
        self, path: Path, on_change: Callable[[], None] | None = None
    ) -> None:
        self.path = path
        self.on_change = on_change
        self.profile_generation = 0
        self.max_client = None
        self.pending_telegram_receipts = {}
        self.pending_telegram_failures = {}
        self.pending_telegram_edits = {}
        self.pending_manual_max_receipts = {}
        self.pending_group_max_receipts = {}

    def initialize(self, super_admin_id: int, assembly_group_chat_id: int) -> None:
        if super_admin_id <= 0:
            raise ValueError("super_admin_id должен быть положительным Telegram ID")
        if assembly_group_chat_id == 0:
            raise ValueError("ID группового чата не может быть равен нулю")

        directory_fd = open_private_directory(self.path.parent, create=True)
        os.close(directory_fd)
        self._ensure_private_database_file()
        with self._connection(origin="startup") as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS assembly_editors (
                    membership_id INTEGER PRIMARY KEY,
                    scopes_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS schedule_notes (
                    source_key TEXT PRIMARY KEY,
                    digest TEXT NOT NULL,
                    checked_at TEXT NOT NULL,
                    notes_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS services (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    aliases_json TEXT NOT NULL,
                    assignment_layout TEXT NOT NULL
                        CHECK (assignment_layout IN ('pairs', 'single')),
                    group_chat_id INTEGER,
                    enabled INTEGER NOT NULL DEFAULT 0
                        CHECK (enabled IN (0, 1)),
                    reminder_days INTEGER NOT NULL DEFAULT 1
                        CHECK (reminder_days >= 0),
                    reminder_time TEXT NOT NULL DEFAULT '18:00',
                    group_template TEXT,
                    personal_templates_json TEXT,
                    group_reminder_ttl_hours INTEGER
                        CHECK (group_reminder_ttl_hours BETWEEN 1 AND 47)
                );

                CREATE TABLE IF NOT EXISTS max_poll_cursors (
                    account_key TEXT PRIMARY KEY,
                    marker INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS max_group_chats (
                    service_id TEXT PRIMARY KEY REFERENCES services(id),
                    chat_id INTEGER NOT NULL UNIQUE,
                    title TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS max_link_codes (
                    service_id TEXT PRIMARY KEY REFERENCES services(id),
                    digest TEXT NOT NULL UNIQUE,
                    actor_id INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    candidate_id INTEGER,
                    candidate_title TEXT
                );
                CREATE TABLE IF NOT EXISTS max_messages (
                    id INTEGER PRIMARY KEY,
                    service_id TEXT NOT NULL REFERENCES services(id),
                    chat_id INTEGER NOT NULL,
                    event_key TEXT NOT NULL,
                    parts_json TEXT,
                    replacement_json TEXT,
                    next_part INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(service_id, chat_id, event_key)
                );
                CREATE TABLE IF NOT EXISTS max_publication_images (
                    message_id INTEGER PRIMARY KEY REFERENCES max_messages(id) ON DELETE CASCADE,
                    part INTEGER NOT NULL,
                    png BLOB NOT NULL,
                    token TEXT
                );
                CREATE TABLE IF NOT EXISTS max_schedule_publications (
                    service_id TEXT NOT NULL REFERENCES services(id),
                    month TEXT NOT NULL,
                    signature TEXT NOT NULL,
                    assignments_json TEXT NOT NULL,
                    PRIMARY KEY(service_id, month)
                );

                CREATE TABLE IF NOT EXISTS max_schedule_failures (
                    service_id TEXT NOT NULL REFERENCES services(id),
                    month TEXT NOT NULL,
                    chat_id INTEGER NOT NULL,
                    PRIMARY KEY (service_id, month, chat_id)
                );

                CREATE TABLE IF NOT EXISTS max_chat_schedule_history (
                    service_id TEXT NOT NULL REFERENCES services(id),
                    chat_id INTEGER NOT NULL,
                    month TEXT NOT NULL,
                    signature TEXT NOT NULL,
                    assignments_json TEXT NOT NULL,
                    PRIMARY KEY(service_id, chat_id, month)
                );

                CREATE TABLE IF NOT EXISTS system_release_history (
                    environment TEXT NOT NULL,
                    host TEXT NOT NULL,
                    sha TEXT NOT NULL,
                    installed_at TEXT NOT NULL,
                    observed_at TEXT NOT NULL,
                    PRIMARY KEY (environment, host, sha, installed_at)
                );

                CREATE TABLE IF NOT EXISTS system_release_metadata (
                    sha TEXT NOT NULL,
                    branch TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    observed_at TEXT NOT NULL,
                    PRIMARY KEY (sha, branch)
                );

                CREATE TABLE IF NOT EXISTS super_admins (
                    telegram_id INTEGER PRIMARY KEY CHECK (telegram_id > 0),
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS service_admins (
                    service_id TEXT NOT NULL REFERENCES services(id) ON DELETE CASCADE,
                    telegram_id INTEGER NOT NULL CHECK (telegram_id > 0),
                    username TEXT NOT NULL DEFAULT '',
                    display_name TEXT NOT NULL DEFAULT '',
                    created_by INTEGER NOT NULL CHECK (created_by > 0),
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (service_id, telegram_id)
                );

                CREATE TABLE IF NOT EXISTS responsible_contacts (
                    service_id TEXT NOT NULL REFERENCES services(id) ON DELETE CASCADE,
                    task TEXT NOT NULL,
                    name TEXT NOT NULL,
                    telegram_id INTEGER NOT NULL CHECK (telegram_id > 0),
                    username TEXT NOT NULL DEFAULT '',
                    updated_by INTEGER NOT NULL CHECK (updated_by > 0),
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (service_id, task, telegram_id)
                );

                CREATE TABLE IF NOT EXISTS user_notification_prefs (
                    service_id TEXT NOT NULL REFERENCES services(id)
                        ON DELETE CASCADE,
                    actor_id INTEGER NOT NULL CHECK (actor_id > 0),
                    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
                    PRIMARY KEY (actor_id, service_id)
                );

                CREATE TABLE IF NOT EXISTS user_reminder_texts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor_id INTEGER NOT NULL CHECK (actor_id > 0),
                    service_id TEXT NOT NULL REFERENCES services(id)
                        ON DELETE CASCADE,
                    task TEXT NOT NULL,
                    body TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (actor_id, service_id, task)
                );

                CREATE TABLE IF NOT EXISTS user_reminder_schedules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    text_id INTEGER NOT NULL REFERENCES user_reminder_texts(id)
                        ON DELETE CASCADE,
                    reminder_days INTEGER NOT NULL
                        CHECK (reminder_days BETWEEN 0 AND 6),
                    reminder_time TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1
                        CHECK (enabled IN (0, 1))
                );

                -- Сводка на месяц (этап 4.1): личная, перед первым
                -- воскресеньем месяца; по умолчанию выключена.
                CREATE TABLE IF NOT EXISTS user_month_summaries (
                    telegram_id INTEGER PRIMARY KEY CHECK (telegram_id > 0),
                    enabled INTEGER NOT NULL DEFAULT 0
                        CHECK (enabled IN (0, 1)),
                    reminder_days INTEGER NOT NULL DEFAULT 1
                        CHECK (reminder_days BETWEEN 0 AND 6),
                    reminder_time TEXT NOT NULL DEFAULT '18:00',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS month_summary_deliveries (
                    telegram_id INTEGER NOT NULL,
                    month TEXT NOT NULL,
                    delivered_at TEXT NOT NULL,
                    PRIMARY KEY (telegram_id, month)
                );

                -- Опрос готовности (этап 5): настройки служения, опрос
                -- на месяц (один Telegram-опрос по датам), ответы.
                CREATE TABLE IF NOT EXISTS readiness_settings (
                    service_id TEXT PRIMARY KEY REFERENCES services(id)
                        ON DELETE CASCADE,
                    enabled INTEGER NOT NULL DEFAULT 0
                        CHECK (enabled IN (0, 1)),
                    start_time TEXT NOT NULL DEFAULT '10:00',
                    duration_days INTEGER NOT NULL DEFAULT 3
                        CHECK (duration_days BETWEEN 1 AND 6),
                    deadline_time TEXT NOT NULL DEFAULT '20:00',
                    remind_days INTEGER NOT NULL DEFAULT 1
                        CHECK (remind_days BETWEEN 0 AND 5),
                    enabled_at TEXT,
                    intro_template TEXT,
                    reminder_template TEXT,
                    closed_template TEXT,
                    chat_reminder_template TEXT,
                    question_template TEXT,
                    plan_title_template TEXT,
                    plan_update_template TEXT,
                    -- Свои короткие фразы ({имя: текст}), см. READINESS_PHRASES.
                    phrases_json TEXT NOT NULL DEFAULT '{}',
                    -- Лимит служений человека в месяц (для всех): минимум и
                    -- максимум (NULL — без ограничения).
                    month_min INTEGER NOT NULL DEFAULT 0,
                    month_max INTEGER,
                    -- «Нужно людей» служения без задач (оно — одна задача).
                    people_needed INTEGER NOT NULL DEFAULT 1,
                    people_max INTEGER,
                    -- Окно дней служения от воскресенья (Уборка: −1…+1).
                    day_from INTEGER NOT NULL DEFAULT 0,
                    day_to INTEGER NOT NULL DEFAULT 0,
                    reverse_poll INTEGER NOT NULL DEFAULT 0
                        CHECK (reverse_poll IN (0, 1)),
                    dates_only INTEGER NOT NULL DEFAULT 0
                        CHECK (dates_only IN (0, 1)),
                    hide_poll_task_names INTEGER NOT NULL DEFAULT 0
                        CHECK (hide_poll_task_names IN (0, 1)),
                    allocation_priority INTEGER NOT NULL DEFAULT 1
                        CHECK (allocation_priority IN (1, 2)),
                    updated_at TEXT NOT NULL
                );

                -- Подсказка нижней клавиатуры навигации: ID сообщений
                -- переживают перезапуск бота, старая подсказка удаляется.
                CREATE TABLE IF NOT EXISTS nav_hints (
                    telegram_id INTEGER PRIMARY KEY,
                    message_ids_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS readiness_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service_id TEXT NOT NULL REFERENCES services(id)
                        ON DELETE CASCADE,
                    month TEXT NOT NULL,
                    status TEXT NOT NULL
                        CHECK (status IN ('open', 'closed', 'skipped')),
                    dates_json TEXT NOT NULL DEFAULT '[]',
                    options_json TEXT NOT NULL DEFAULT '[]',
                    reverse_poll INTEGER NOT NULL DEFAULT 0
                        CHECK (reverse_poll IN (0, 1)),
                    all_dates_option INTEGER NOT NULL DEFAULT 0
                        CHECK (all_dates_option IN (0, 1)),
                    poll_id TEXT UNIQUE,
                    chat_id INTEGER,
                    message_id INTEGER,
                    intro_message_id INTEGER,
                    deadline TEXT,
                    created_at TEXT NOT NULL,
                    closed_at TEXT,
                    poll_stopped INTEGER NOT NULL DEFAULT 0,
                    result_sent INTEGER NOT NULL DEFAULT 0,
                    closed_announced INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (service_id, month)
                );

                -- График месяца по итогам опроса (этап 5.4–5.5): рабочая
                -- копия (slots) и утверждённая (approved — опубликована
                -- в чате). Отличаются — правки ещё не опубликованы.
                CREATE TABLE IF NOT EXISTS pending_schedule_cleanup (
                    service_id TEXT NOT NULL REFERENCES services(id) ON DELETE CASCADE,
                    month TEXT NOT NULL,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    superseded INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (service_id, chat_id, message_id)
                );

                CREATE TABLE IF NOT EXISTS pending_replacement_notices (
                    id TEXT PRIMARY KEY,
                    service_id TEXT NOT NULL REFERENCES services(id) ON DELETE CASCADE,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    retry_after TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS pending_replacement_poll_stops (
                    poll_id TEXT PRIMARY KEY REFERENCES replacement_polls(poll_id) ON DELETE CASCADE,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    retry_after TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS schedule_plans (
                    service_id TEXT NOT NULL REFERENCES services(id)
                        ON DELETE CASCADE,
                    month TEXT NOT NULL,
                    run_id INTEGER,
                    -- poll — по итогам опроса, excel — загружен из файла.
                    source TEXT NOT NULL DEFAULT 'poll'
                        CHECK (source IN ('poll', 'excel')),
                    dates_json TEXT NOT NULL,
                    tasks_json TEXT NOT NULL,
                    slots_json TEXT NOT NULL,
                    last_served_json TEXT NOT NULL DEFAULT '{}',
                    note TEXT,
                    edited INTEGER NOT NULL DEFAULT 0,
                    approved_json TEXT,
                    approved_by INTEGER,
                    approved_at TEXT,
                    chat_id INTEGER,
                    message_id INTEGER,
                    -- После утверждения сменились дни служения.
                    republish INTEGER NOT NULL DEFAULT 0,
                    publication_stale INTEGER NOT NULL DEFAULT 0,
                    -- День на дату для человека: дата → ключ → сдвиг от вс;
                    -- approved_days_json — как опубликовано.
                    days_json TEXT NOT NULL DEFAULT '{}',
                    approved_days_json TEXT,
                    -- Фактический день служения каждого в опубликованном
                    -- графике (дата → ключ → сдвиг): для интервалов следующего
                    -- месяца, даже если свой день потом изменят.
                    served_offsets_json TEXT,
                    -- Задачи (с днями) опубликованной копии: напоминания
                    -- по утверждённому, а не по правкам рабочей копии.
                    approved_tasks_json TEXT,
                    -- Фактический сдвиг каждого назначения на момент публикации:
                    -- дата → задача → человек → сдвиг от воскресенья.
                    approved_slot_days_json TEXT,
                    approved_fixed_days_json TEXT,
                    -- Закреплённая публикация в чате: id всех её частей
                    -- (правится при обновлении) и график первой публикации
                    -- ({"slots", "days"}) — изменения под графиком от него.
                    message_ids_json TEXT,
                    baseline_json TEXT,
                    -- Тема чата публикации: где сообщение на самом деле
                    -- (закрытая тема — в общей) и какую выбрали (/here):
                    -- выбранная сменилась — новая публикация.
                    thread_id INTEGER,
                    target_thread_id INTEGER,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (service_id, month)
                );

                -- A restarted poll can be deleted. Its historical launch ID and
                -- the optional pre-migration version reference must survive it.
                CREATE TABLE IF NOT EXISTS schedule_draft_archives (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service_id TEXT NOT NULL REFERENCES services(id),
                    month TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    actor_id INTEGER CHECK(actor_id > 0),
                    actor_label TEXT NOT NULL,
                    reason TEXT NOT NULL CHECK(reason IN ('poll','manual','restore','calculate','excel')),
                    launch_id INTEGER UNIQUE,
                    version_id INTEGER,
                    snapshot_json TEXT NOT NULL,
                    CHECK ((reason = 'poll') = (launch_id IS NOT NULL))
                );
                CREATE INDEX IF NOT EXISTS draft_archive_month
                    ON schedule_draft_archives(service_id,month,id);

                -- Личные напоминания об опросе — отметка на человека после
                -- доставки: временный сбой повторяется следующей минутой.
                CREATE TABLE IF NOT EXISTS readiness_reminders (
                    run_id INTEGER NOT NULL REFERENCES readiness_runs(id)
                        ON DELETE CASCADE,
                    telegram_id INTEGER NOT NULL,
                    sent_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, telegram_id)
                );

                CREATE TABLE IF NOT EXISTS readiness_answers (
                    run_id INTEGER NOT NULL REFERENCES readiness_runs(id)
                        ON DELETE CASCADE,
                    telegram_id INTEGER NOT NULL CHECK (telegram_id > 0),
                    username TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL DEFAULT '',
                    dates_json TEXT NOT NULL,
                    answered_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, telegram_id)
                );

                -- Разовые уведомления опроса: превью админам, напоминание.
                CREATE TABLE IF NOT EXISTS readiness_notices (
                    service_id TEXT NOT NULL,
                    month TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    sent_at TEXT NOT NULL,
                    PRIMARY KEY (service_id, month, kind)
                );

                CREATE TABLE IF NOT EXISTS user_reminder_deliveries (
                    schedule_id INTEGER NOT NULL
                        REFERENCES user_reminder_schedules(id) ON DELETE CASCADE,
                    event_date TEXT NOT NULL,
                    delivered_at TEXT NOT NULL,
                    PRIMARY KEY (schedule_id, event_date)
                );

                CREATE TABLE IF NOT EXISTS configuration_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor_id INTEGER NOT NULL CHECK (actor_id > 0),
                    action TEXT NOT NULL,
                    service_id TEXT,
                    details_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runtime_counters (
                    name TEXT PRIMARY KEY,
                    next_value INTEGER NOT NULL
                        CHECK (next_value >= 0 AND next_value <= 2147483647)
                );

                -- Deprecated: retained for migration and rollback compatibility.
                CREATE TABLE IF NOT EXISTS service_reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service_id TEXT NOT NULL REFERENCES services(id)
                        ON DELETE CASCADE,
                    reminder_days INTEGER NOT NULL CHECK (reminder_days >= 0),
                    reminder_time TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS service_reminder_deliveries (
                    service_id TEXT NOT NULL,
                    reminder_id INTEGER NOT NULL,
                    event_date TEXT NOT NULL,
                    recipient_key TEXT NOT NULL,
                    delivered_at TEXT NOT NULL,
                    PRIMARY KEY (
                        service_id, reminder_id, event_date, recipient_key
                    )
                );

                CREATE TABLE IF NOT EXISTS service_reminder_migrations (
                    name TEXT PRIMARY KEY
                );

                CREATE TABLE IF NOT EXISTS group_reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service_id TEXT NOT NULL REFERENCES services(id)
                        ON DELETE CASCADE,
                    body TEXT,
                    reminder_days INTEGER NOT NULL
                        CHECK (reminder_days >= 0),
                    reminder_time TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1
                        CHECK (enabled IN (0, 1)),
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    ttl_hours INTEGER CHECK (ttl_hours BETWEEN 1 AND 47)
                );

                CREATE INDEX IF NOT EXISTS idx_group_reminders_service
                    ON group_reminders(service_id);

                CREATE TABLE IF NOT EXISTS reminder_edit_targets (
                    service_id TEXT NOT NULL REFERENCES services(id) ON DELETE CASCADE,
                    reminder_id INTEGER NOT NULL REFERENCES group_reminders(id) ON DELETE CASCADE,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    event_date TEXT NOT NULL,
                    source_sunday TEXT,
                    sent_day TEXT NOT NULL,
                    expires_at TEXT,
                    fingerprint TEXT NOT NULL,
                    checked_at TEXT NOT NULL,
                    checked_revision INTEGER NOT NULL DEFAULT 0,
                    retry_after TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (chat_id, message_id)
                );

                CREATE TABLE IF NOT EXISTS reminder_edit_sources (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    service_id TEXT NOT NULL,
                    sunday TEXT NOT NULL,
                    PRIMARY KEY (chat_id, message_id, service_id, sunday),
                    FOREIGN KEY (chat_id, message_id)
                        REFERENCES reminder_edit_targets(chat_id, message_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS group_reminder_deliveries (
                    reminder_id INTEGER NOT NULL
                        REFERENCES group_reminders(id) ON DELETE CASCADE,
                    event_date TEXT NOT NULL,
                    recipient_key TEXT NOT NULL,
                    delivered_at TEXT NOT NULL,
                    PRIMARY KEY (reminder_id, event_date, recipient_key)
                );

                CREATE TABLE IF NOT EXISTS max_group_reminder_parts (
                    reminder_id INTEGER NOT NULL
                        REFERENCES group_reminders(id) ON DELETE CASCADE,
                    event_date TEXT NOT NULL,
                    chat_id INTEGER NOT NULL,
                    parts_json TEXT NOT NULL,
                    version TEXT NOT NULL,
                    next_part INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (reminder_id, event_date, chat_id)
                );

                CREATE TABLE IF NOT EXISTS group_reminder_expiry_captures (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service_id TEXT NOT NULL,
                    reminder_id INTEGER NOT NULL,
                    event_date TEXT NOT NULL,
                    message_refs_json TEXT NOT NULL,
                    ttl_hours INTEGER NOT NULL,
                    sent_at TEXT NOT NULL,
                    UNIQUE (
                        service_id, reminder_id, event_date, message_refs_json
                    )
                );

                CREATE TABLE IF NOT EXISTS pending_range_reports (
                    service_id TEXT NOT NULL REFERENCES services(id) ON DELETE CASCADE,
                    source_sunday TEXT NOT NULL,
                    generation INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (service_id, source_sunday)
                );

                CREATE TABLE IF NOT EXISTS group_reminder_message_expirations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service_id TEXT NOT NULL,
                    reminder_id INTEGER NOT NULL,
                    event_date TEXT NOT NULL,
                    chat_id INTEGER NOT NULL CHECK (chat_id < 0),
                    message_id INTEGER NOT NULL CHECK (message_id > 0),
                    delete_at TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                    next_attempt_at TEXT,
                    failed_at TEXT,
                    last_error TEXT,
                    UNIQUE (chat_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS idx_group_message_expiry_due
                    ON group_reminder_message_expirations(
                        delete_at, next_attempt_at
                    );

                CREATE TABLE IF NOT EXISTS group_reminder_expiry_warnings (
                    expiration_id INTEGER PRIMARY KEY,
                    message TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS group_reminder_migrations (
                    name TEXT PRIMARY KEY
                );

                CREATE TABLE IF NOT EXISTS service_tasks (
                    service_id TEXT NOT NULL REFERENCES services(id)
                        ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1
                        CHECK (enabled IN (0, 1)),
                    aliases_json TEXT NOT NULL DEFAULT '[]',
                    source TEXT NOT NULL
                        CHECK (source IN ('catalog', 'admin')),
                    people_needed INTEGER NOT NULL DEFAULT 1
                        CHECK (people_needed BETWEEN 1 AND 5),
                    people_max INTEGER,
                    -- Свой день задачи: сдвиг от воскресенья (спевка — −4).
                    day_offset INTEGER,
                    -- «🔗 В одну неделю»: отмеченные задачи один человек
                    -- берёт вместе (звук + спевка).
                    same_week INTEGER NOT NULL DEFAULT 0
                        CHECK (same_week IN (0, 1)),
                    difficulty INTEGER NOT NULL DEFAULT 1
                        CHECK (difficulty BETWEEN 1 AND 3),
                    show_schedule_label INTEGER NOT NULL DEFAULT 0
                        CHECK (show_schedule_label IN (0, 1)),
                    PRIMARY KEY (service_id, name)
                );

                CREATE TABLE IF NOT EXISTS catalog_migrations (
                    name TEXT PRIMARY KEY
                );

                CREATE TABLE IF NOT EXISTS event_notes (
                    event_sunday TEXT PRIMARY KEY,
                    draft_body TEXT NOT NULL DEFAULT '',
                    draft_targets_json TEXT NOT NULL DEFAULT 'null',
                    published_body TEXT,
                    published_targets_json TEXT,
                    updated_by INTEGER NOT NULL CHECK (updated_by > 0),
                    updated_at TEXT NOT NULL,
                    published_by INTEGER CHECK (
                        published_by IS NULL OR published_by > 0
                    ),
                    published_at TEXT
                );

                CREATE TABLE IF NOT EXISTS event_note_deliveries (
                    event_sunday TEXT NOT NULL,
                    service_id TEXT NOT NULL,
                    delivered_at TEXT NOT NULL,
                    PRIMARY KEY (event_sunday, service_id)
                );

                CREATE TABLE IF NOT EXISTS event_note_expiry_alerts (
                    event_sunday TEXT NOT NULL,
                    service_id TEXT NOT NULL,
                    PRIMARY KEY (event_sunday, service_id)
                );

                CREATE TABLE IF NOT EXISTS service_task_dependencies (
                    service_id TEXT NOT NULL,
                    task TEXT NOT NULL,
                    anchors_json TEXT NOT NULL,
                    PRIMARY KEY (service_id, task),
                    FOREIGN KEY (service_id, task)
                        REFERENCES service_tasks(service_id, name) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS service_members (
                    service_id TEXT NOT NULL REFERENCES services(id)
                        ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    telegram_id INTEGER
                        CHECK (telegram_id IS NULL OR telegram_id > 0),
                    username TEXT NOT NULL DEFAULT '',
                    tasks_json TEXT NOT NULL DEFAULT '[]',
                    in_list INTEGER NOT NULL DEFAULT 0
                        CHECK (in_list IN (0, 1)),
                    source TEXT NOT NULL
                        CHECK (source IN ('excel', 'manual', 'legacy')),
                    -- Задачи заданы в боте: «Списки» их не перезаписывают.
                    tasks_manual INTEGER NOT NULL DEFAULT 0,
                    -- Личный день служения: сдвиг от воскресенья (чт = −3).
                    day_offset INTEGER,
                    -- Личный лимит служений в месяц (главнее лимита
                    -- служения): month_min NULL — как у служения.
                    month_min INTEGER,
                    month_max INTEGER,
                    -- Задачи «в одну неделю» (звук + спевка): JSON-список;
                    -- NULL — как у служения (задачи с отметкой «🔗»).
                    week_tasks_json TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (service_id, name)
                );

                CREATE TABLE IF NOT EXISTS member_together (
                    service_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    peer_service_id TEXT NOT NULL,
                    peer_name TEXT NOT NULL,
                    created_by INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (service_id, name),
                    UNIQUE (peer_service_id, peer_name),
                    CHECK (service_id != peer_service_id OR name != peer_name),
                    FOREIGN KEY (service_id, name)
                        REFERENCES service_members(service_id, name)
                        ON DELETE CASCADE ON UPDATE CASCADE,
                    FOREIGN KEY (peer_service_id, peer_name)
                        REFERENCES service_members(service_id, name)
                        ON DELETE CASCADE ON UPDATE CASCADE
                );

                CREATE TABLE IF NOT EXISTS service_display_names (
                    service_id TEXT NOT NULL REFERENCES services(id)
                        ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    short_name TEXT NOT NULL,
                    PRIMARY KEY (service_id, name)
                );

                -- Убранные из состава в боте: «Списки» Excel их не
                -- возвращают, пока человека не добавят в боте снова.
                CREATE TABLE IF NOT EXISTS service_member_exclusions (
                    service_id TEXT NOT NULL REFERENCES services(id)
                        ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (service_id, name)
                );

                -- Какой Telegram ID носил @username, когда бот его видел
                -- (сообщение, нажатие, ответ на опрос): username может
                -- перейти к другому человеку, правки админа — не наблюдение.
                CREATE TABLE IF NOT EXISTS seen_usernames (
                    username TEXT PRIMARY KEY,
                    telegram_id INTEGER NOT NULL CHECK (telegram_id > 0),
                    seen_at TEXT NOT NULL
                );

                -- Привязка только по @username: Telegram ID станет известен,
                -- когда человек напишет боту (нажмёт кнопку, ответит на
                -- опрос). task = '' — во всех задачах человека (карточка).
                CREATE TABLE IF NOT EXISTS username_bindings (
                    service_id TEXT NOT NULL REFERENCES services(id)
                        ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    task TEXT NOT NULL DEFAULT '',
                    username TEXT NOT NULL,
                    tasks_json TEXT NOT NULL DEFAULT '[]',
                    actor_id INTEGER NOT NULL CHECK (actor_id > 0),
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (service_id, name, task)
                );

                -- Ответы на личные напоминания (этап 3.2): «Принял» или
                -- «Не смогу» по задаче на дату события.
                CREATE TABLE IF NOT EXISTS service_confirmations (
                    service_id TEXT NOT NULL REFERENCES services(id)
                        ON DELETE CASCADE,
                    event_date TEXT NOT NULL,
                    task TEXT NOT NULL,
                    telegram_id INTEGER NOT NULL CHECK (telegram_id > 0),
                    name TEXT NOT NULL,
                    status TEXT NOT NULL
                        CHECK (status IN ('confirmed', 'declined')),
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (service_id, event_date, task, telegram_id)
                );

                -- Отправленные отчёты админам служения: редактируются при
                -- подтверждениях; диапазонный отчёт хранит назначения по датам.
                CREATE TABLE IF NOT EXISTS admin_report_messages (
                    service_id TEXT NOT NULL REFERENCES services(id)
                        ON DELETE CASCADE,
                    event_date TEXT NOT NULL,
                    admin_id INTEGER NOT NULL CHECK (admin_id > 0),
                    message_id INTEGER NOT NULL,
                    assignments_json TEXT NOT NULL,
                    source_sunday TEXT,
                    shared_ordinary INTEGER NOT NULL DEFAULT 0,
                    approved_ordinary INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (service_id, event_date, admin_id)
                );

                -- Замена ответственного на одну дату (этап 3.3); главнее
                -- графика. old_name — кого заменили (из графика или прошлая
                -- замена), new_name — кто вместо него.
                CREATE TABLE IF NOT EXISTS service_replacements (
                    service_id TEXT NOT NULL REFERENCES services(id)
                        ON DELETE CASCADE,
                    event_date TEXT NOT NULL,
                    task TEXT NOT NULL,
                    old_name TEXT NOT NULL,
                    new_name TEXT NOT NULL,
                    telegram_id INTEGER
                        CHECK (telegram_id IS NULL OR telegram_id > 0),
                    username TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL CHECK (source IN ('poll', 'admin')),
                    created_by INTEGER,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (service_id, event_date, task, old_name)
                );

                CREATE TABLE IF NOT EXISTS service_replacement_history (
                    service_id TEXT NOT NULL, event_date TEXT NOT NULL,
                    task TEXT NOT NULL, old_name TEXT NOT NULL, new_name TEXT NOT NULL,
                    telegram_id INTEGER, username TEXT NOT NULL, source TEXT NOT NULL,
                    created_by INTEGER, created_at TEXT NOT NULL, source_sunday TEXT
                );

                -- Опросы «Кто сможет…» в чате служения (этап 3.3).
                CREATE TABLE IF NOT EXISTS replacement_polls (
                    poll_id TEXT PRIMARY KEY,
                    service_id TEXT NOT NULL REFERENCES services(id)
                        ON DELETE CASCADE,
                    event_date TEXT NOT NULL,
                    task TEXT NOT NULL,
                    old_name TEXT NOT NULL,
                    old_telegram_id INTEGER,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    notice_message_id INTEGER,
                    deadline TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open'
                        CHECK (status IN ('open', 'closed')),
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS replacement_poll_answers (
                    poll_id TEXT NOT NULL REFERENCES replacement_polls(poll_id)
                        ON DELETE CASCADE,
                    telegram_id INTEGER NOT NULL CHECK (telegram_id > 0),
                    username TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL DEFAULT '',
                    can INTEGER NOT NULL CHECK (can IN (0, 1)),
                    answered_at TEXT NOT NULL,
                    PRIMARY KEY (poll_id, telegram_id)
                );

                CREATE TABLE IF NOT EXISTS group_reminder_legacy_ids (
                    legacy_id INTEGER PRIMARY KEY,
                    reminder_id INTEGER NOT NULL
                        REFERENCES group_reminders(id) ON DELETE CASCADE
                );
                """
            )
            reminder_indexes = connection.execute(
                "PRAGMA index_list(service_reminders)"
            ).fetchall()
            if any(row["unique"] for row in reminder_indexes):
                connection.executescript(
                    """
                    BEGIN IMMEDIATE;
                    CREATE TABLE service_reminders_v2 (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        service_id TEXT NOT NULL REFERENCES services(id)
                            ON DELETE CASCADE,
                        reminder_days INTEGER NOT NULL
                            CHECK (reminder_days >= 0),
                        reminder_time TEXT NOT NULL
                    );
                    INSERT INTO service_reminders_v2 (
                        id, service_id, reminder_days, reminder_time
                    )
                    SELECT id, service_id, reminder_days, reminder_time
                    FROM service_reminders;
                    DROP TABLE service_reminders;
                    ALTER TABLE service_reminders_v2
                        RENAME TO service_reminders;
                    """
                )
            admin_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(service_admins)"
                )
            }
            if "username" not in admin_columns:
                connection.execute(
                    "ALTER TABLE service_admins "
                    "ADD COLUMN username TEXT NOT NULL DEFAULT ''"
                )
            preference_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(user_notification_prefs)"
                )
            }
            if "actor_id" not in preference_columns:
                enabled_column = (
                    "enabled"
                    if "enabled" in preference_columns
                    else (
                        "user_notifications_enabled"
                        if "user_notifications_enabled" in preference_columns
                        else "0"
                    )
                )
                connection.executescript(
                    f"""
                    BEGIN IMMEDIATE;
                    CREATE TABLE user_notification_prefs_v2 (
                        actor_id INTEGER NOT NULL CHECK (actor_id > 0),
                        service_id TEXT NOT NULL REFERENCES services(id)
                            ON DELETE CASCADE,
                        enabled INTEGER NOT NULL DEFAULT 0
                            CHECK (enabled IN (0, 1)),
                        PRIMARY KEY (actor_id, service_id)
                    );
                    INSERT OR IGNORE INTO user_notification_prefs_v2 (
                        actor_id, service_id, enabled
                    )
                    SELECT telegram_id, service_id, {enabled_column}
                    FROM user_notification_prefs;
                    DROP TABLE user_notification_prefs;
                    ALTER TABLE user_notification_prefs_v2
                    RENAME TO user_notification_prefs;
                    """
                )
                preference_columns = {"actor_id", "service_id", "enabled"}
            if "enabled" not in preference_columns:
                connection.execute(
                    "ALTER TABLE user_notification_prefs "
                    "ADD COLUMN enabled INTEGER NOT NULL DEFAULT 0 "
                    "CHECK (enabled IN (0, 1))"
                )
                if "user_notifications_enabled" in preference_columns:
                    connection.execute(
                        "UPDATE user_notification_prefs "
                        "SET enabled = user_notifications_enabled"
                    )
            contact_primary_key = [
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(responsible_contacts)"
                )
                if row["pk"]
            ]
            if contact_primary_key not in (["service_id", "task", "telegram_id"], ["contact_id"]):
                connection.executescript(
                    """
                    BEGIN IMMEDIATE;
                    DROP TABLE IF EXISTS responsible_contacts_v2;
                    CREATE TABLE responsible_contacts_v2 (
                        service_id TEXT NOT NULL
                            REFERENCES services(id) ON DELETE CASCADE,
                        task TEXT NOT NULL,
                        name TEXT NOT NULL,
                        telegram_id INTEGER NOT NULL CHECK (telegram_id > 0),
                        username TEXT NOT NULL DEFAULT '',
                        updated_by INTEGER NOT NULL CHECK (updated_by > 0),
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (service_id, task, telegram_id)
                    );
                    INSERT INTO responsible_contacts_v2 (
                        service_id, task, name, telegram_id, username,
                        updated_by, updated_at
                    )
                    SELECT service_id, task, name, telegram_id, username,
                           updated_by, updated_at
                    FROM responsible_contacts
                    WHERE rowid IN (
                        SELECT MAX(rowid)
                        FROM responsible_contacts
                        GROUP BY service_id, task, telegram_id
                    );
                    DROP TABLE responsible_contacts;
                    ALTER TABLE responsible_contacts_v2
                    RENAME TO responsible_contacts;
                    COMMIT;
                    """
                )
            # The account identifies a contact within a task. A second
            # account with the same spelling must survive every restart.
            connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS protect_namesake_contacts
                BEFORE DELETE ON responsible_contacts
                WHEN EXISTS (
                    SELECT 1 FROM responsible_contacts c
                    WHERE c.service_id=OLD.service_id AND c.task=OLD.task
                      AND c.name=OLD.name AND c.telegram_id<>OLD.telegram_id
                ) AND NOT EXISTS (
                    SELECT 1 FROM pragma_function_list WHERE name='reminder_contact_ids_v1'
                )
                BEGIN
                    SELECT RAISE(ABORT, 'Incompatible contact migration: restore matching backup');
                END
                """
            )
            if any(row["name"] == "idx_responsible_contacts_name" and row["unique"]
                   for row in connection.execute("PRAGMA index_list(responsible_contacts)")):
                connection.execute("DROP INDEX idx_responsible_contacts_name")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_responsible_contacts_name "
                "ON responsible_contacts(service_id, task, name)"
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO user_notification_prefs (
                    actor_id, service_id, enabled
                )
                SELECT DISTINCT telegram_id, service_id, 0
                FROM responsible_contacts
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_urtexts_actor "
                "ON user_reminder_texts(actor_id, service_id)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_urschedules_text "
                "ON user_reminder_schedules(text_id)"
            )
            connection.execute(
                """
                DELETE FROM user_notification_prefs
                WHERE NOT EXISTS (
                    SELECT 1 FROM responsible_contacts
                    WHERE responsible_contacts.service_id =
                              user_notification_prefs.service_id
                      AND responsible_contacts.telegram_id =
                              user_notification_prefs.actor_id
                )
                """
            )
            connection.execute(
                "INSERT OR IGNORE INTO runtime_counters (name, next_value) "
                "VALUES ('telegram_share_request_id', ?)",
                (secrets.randbelow(2**30) + 2**30,),
            )
            now = _utc_now()
            if "generation" not in {
                row["name"] for row in connection.execute("PRAGMA table_info(pending_range_reports)")
            }:
                connection.execute(
                    "ALTER TABLE pending_range_reports ADD COLUMN generation INTEGER NOT NULL DEFAULT 1"
                )
            reminder_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(group_reminders)"
                )
            }
            if "task" not in reminder_columns:
                # Задача напоминания (этап 3.1); NULL — все задачи служения.
                connection.execute(
                    "ALTER TABLE group_reminders ADD COLUMN task TEXT"
                )
            for column in ("active_from", "active_until"):
                if column not in reminder_columns:
                    # Период по датам воскресений (этап 4.2); NULL — без границы.
                    connection.execute(
                        f"ALTER TABLE group_reminders ADD COLUMN {column} TEXT"
                    )
            task_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(service_tasks)")
            }
            if "people_needed" not in task_columns:
                # Сколько людей нужно в задаче (этап 5.4).
                connection.execute(
                    "ALTER TABLE service_tasks ADD COLUMN people_needed "
                    "INTEGER NOT NULL DEFAULT 1 "
                    "CHECK (people_needed BETWEEN 1 AND 5)"
                )
            # Опрос готовности (этап 5): колонки, добавленные после
            # первого развёртывания.
            for table, column, ddl in (
                (
                    "services", "group_reminder_ttl_hours",
                    "INTEGER CHECK (group_reminder_ttl_hours BETWEEN 1 AND 47)",
                ),
                ("services", "schedule_publication_format",
                 "TEXT NOT NULL DEFAULT 'text' CHECK (schedule_publication_format IN ('text', 'png'))"),
                ("services", "schedule_publication_show_changes",
                 "INTEGER NOT NULL DEFAULT 1 CHECK (schedule_publication_show_changes IN (0, 1))"),
                ("services", "schedule_publication_update",
                 "TEXT NOT NULL DEFAULT 'edit' CHECK (schedule_publication_update IN ('edit', 'new'))"),
                ("services", "schedule_publication_switch",
                 "TEXT NOT NULL DEFAULT 'replace' CHECK (schedule_publication_switch IN ('replace', 'add'))"),
                (
                    "group_reminders", "ttl_hours",
                    "INTEGER CHECK (ttl_hours BETWEEN 1 AND 47)",
                ),
                ("service_tasks", "people_max", "INTEGER"),
                ("service_task_dependencies", "dependency_mode",
                 "TEXT CHECK (dependency_mode IN ('preferred', 'required'))"),
                ("service_admins", "display_name", "TEXT NOT NULL DEFAULT ''"),
                ("service_tasks", "day_offset", "INTEGER"),
                ("service_tasks", "same_week", "INTEGER NOT NULL DEFAULT 0"),
                (
                    "service_tasks", "difficulty",
                    "INTEGER NOT NULL DEFAULT 1 "
                    "CHECK (difficulty BETWEEN 1 AND 3)",
                ),
                (
                    "service_tasks", "show_schedule_label",
                    "INTEGER NOT NULL DEFAULT 0 CHECK (show_schedule_label IN (0, 1))",
                ),
                ("service_members", "week_tasks_json", "TEXT"),
                ("readiness_settings", "enabled_at", "TEXT"),
                ("readiness_settings", "intro_template", "TEXT"),
                ("readiness_settings", "reminder_template", "TEXT"),
                ("readiness_settings", "closed_template", "TEXT"),
                ("readiness_settings", "chat_reminder_template", "TEXT"),
                ("readiness_settings", "question_template", "TEXT"),
                ("readiness_settings", "plan_title_template", "TEXT"),
                ("readiness_settings", "plan_common_template", "TEXT NOT NULL DEFAULT ''"),
                ("readiness_settings", "plan_update_template", "TEXT"),
                ("readiness_settings", "phrases_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("readiness_settings", "people_needed",
                 "INTEGER NOT NULL DEFAULT 1"),
                ("readiness_settings", "people_max", "INTEGER"),
                ("readiness_settings", "day_from", "INTEGER NOT NULL DEFAULT 0"),
                ("readiness_settings", "day_to", "INTEGER NOT NULL DEFAULT 0"),
                ("readiness_settings", "reverse_poll",
                 "INTEGER NOT NULL DEFAULT 0"),
                ("readiness_settings", "dates_only",
                 "INTEGER NOT NULL DEFAULT 0"),
                ("readiness_settings", "hide_poll_task_names",
                 "INTEGER NOT NULL DEFAULT 0 CHECK (hide_poll_task_names IN (0, 1))"),
                ("readiness_settings", "allocation_priority",
                 "INTEGER NOT NULL DEFAULT 1 CHECK (allocation_priority IN (1, 2))"),
                ("service_members", "day_offset", "INTEGER"),
                ("service_members", "month_min", "INTEGER"),
                ("service_members", "month_max", "INTEGER"),
                ("readiness_settings", "month_min", "INTEGER NOT NULL DEFAULT 0"),
                ("readiness_settings", "month_max", "INTEGER"),
                ("schedule_plans", "reminder_revision", "INTEGER NOT NULL DEFAULT 0"),
                ("schedule_plans", "republish", "INTEGER NOT NULL DEFAULT 0"),
                ("schedule_plans", "publication_stale", "INTEGER NOT NULL DEFAULT 0"),
                ("schedule_plans", "days_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("schedule_plans", "approved_days_json", "TEXT"),
                ("schedule_plans", "served_offsets_json", "TEXT"),
                ("schedule_plans", "approved_tasks_json", "TEXT"),
                ("schedule_plans", "approved_slot_days_json", "TEXT"),
                ("schedule_plans", "approved_fixed_days_json", "TEXT"),
                ("schedule_plans", "approval_warnings_json", "TEXT"),
                ("schedule_plans", "message_ids_json", "TEXT"),
                ("schedule_plans", "publication_format",
                 "TEXT NOT NULL DEFAULT 'text' CHECK (publication_format IN ('text', 'png'))"),
                ("schedule_plans", "additional_publication_json", "TEXT"),
                ("schedule_plans", "baseline_json", "TEXT"),
                ("schedule_plans", "telegram_publication_signature", "TEXT"),
                ("schedule_plans", "thread_id", "INTEGER"),
                ("schedule_plans", "target_thread_id", "INTEGER"),
                ("admin_report_messages", "source_sunday", "TEXT"),
                ("admin_report_messages", "shared_ordinary", "INTEGER NOT NULL DEFAULT 0"),
                ("admin_report_messages", "approved_ordinary", "INTEGER NOT NULL DEFAULT 0"),
                ("service_members", "tasks_manual",
                 "INTEGER NOT NULL DEFAULT 0"),
                ("readiness_runs", "poll_stopped", "INTEGER NOT NULL DEFAULT 0"),
                ("readiness_runs", "result_sent", "INTEGER NOT NULL DEFAULT 0"),
                ("readiness_runs", "closed_announced",
                 "INTEGER NOT NULL DEFAULT 0"),
                ("readiness_answers", "username_seen_at", "TEXT"),
                ("readiness_runs", "options_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("readiness_runs", "reverse_poll",
                 "INTEGER NOT NULL DEFAULT 0"),
                ("readiness_runs", "all_dates_option",
                 "INTEGER NOT NULL DEFAULT 0"),
                ("event_notes", "revision", "INTEGER NOT NULL DEFAULT 1"),
                ("event_notes", "draft_send_at", "TEXT"),
                ("event_notes", "published_send_at", "TEXT"),
                ("service_replacements", "source_sunday", "TEXT"),
                ("service_replacements", "revision", "INTEGER NOT NULL DEFAULT 0"),
                ("service_replacements", "approval_revision", "INTEGER NOT NULL DEFAULT 0"),
                # Existing dev targets recheck legacy replacements (revision 0) once.
                ("reminder_edit_targets", "assignment_weeks", "TEXT"),
                ("reminder_edit_targets", "delivered_at", "TEXT"),
                ("reminder_edit_targets", "checked_revision", "INTEGER NOT NULL DEFAULT -1"),
                ("max_messages", "rejected", "INTEGER NOT NULL DEFAULT 0"),
                ("max_group_reminder_parts", "run_date", "TEXT"),
                ("max_group_reminder_parts", "ordinary_only", "INTEGER NOT NULL DEFAULT 0"),
                ("max_group_reminder_parts", "removed_parts_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("max_group_reminder_parts", "last_day", "TEXT"),
                ("max_group_reminder_parts", "contextual", "INTEGER NOT NULL DEFAULT 0"),
                ("max_group_reminder_parts", "layout_version", "INTEGER NOT NULL DEFAULT 0"),
                ("max_group_reminder_parts", "generation", "TEXT NOT NULL DEFAULT ''"),
                ("max_messages", "telegram_signature", "TEXT"),
                ("max_messages", "schedule_approved_at", "TEXT"),
                ("max_messages", "schedule_notes_stale", "INTEGER NOT NULL DEFAULT 0"),
                ("max_messages", "schedule_note_days_json", "TEXT"),
                ("schedule_plans", "programme_draft_json", "TEXT"),
                ("schedule_plans", "programme_json", "TEXT"),
                ("schedule_plans", "editor_draft", "INTEGER NOT NULL DEFAULT 0"),
                ("schedule_plans", "editor_owners_json", "TEXT"),
                ("schedule_plans", "approved_one_off_json", "TEXT"),
                ("schedule_plans", "approved_exceptions_json", "TEXT"),
                ("schedule_plans", "telegram_approved_at", "TEXT"),
                ("schedule_plans", "max_approved_at", "TEXT"),
                ("schedule_plans", "max_legacy_warnings_json", "TEXT"),
                ("max_schedule_failures", "telegram_signature", "TEXT"),
                ("pending_schedule_cleanup", "superseded", "INTEGER NOT NULL DEFAULT 0"),
            ):
                columns = {
                    row["name"]
                    for row in connection.execute(f"PRAGMA table_info({table})")
                }
                if column not in columns:
                    connection.execute(
                        f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"
                    )
                    if column == "telegram_approved_at":
                        connection.execute(
                            "UPDATE schedule_plans SET telegram_approved_at=approved_at "
                            "WHERE message_id IS NOT NULL AND publication_stale=0"
                        )
                    if column == "max_legacy_warnings_json":
                        # Старый хеш не включал предупреждения. Запоминаем их только при миграции.
                        connection.execute(
                            "UPDATE schedule_plans SET max_legacy_warnings_json=COALESCE(approval_warnings_json, '[]') "
                            "WHERE approved_json IS NOT NULL AND publication_stale=0"
                        )
                    if table == "readiness_runs" and column in {
                        "poll_stopped", "result_sent", "closed_announced"
                    }:
                        # Закрытые до миграции опросы уже подведены — без
                        # повторного итога админам.
                        connection.execute(
                            f"UPDATE readiness_runs SET {column} = 1 "
                            "WHERE status != 'open'"
                        )
                    elif (
                        table == "readiness_runs"
                        and column == "all_dates_option"
                    ):
                        # Старый обратный опрос уже имел вариант «Смогу в любые
                        # даты», а прямой — только вариант «Не смогу».
                        connection.execute(
                            "UPDATE readiness_runs SET all_dates_option = reverse_poll"
                        )
            connection.execute(
                "UPDATE max_group_reminder_parts SET generation=lower(hex(randomblob(16))) WHERE generation=''"
            )
            # Ранняя миграция ошибочно записывала флаг завершения и в
            # новые поля вариантов/режима старых закрытых опросов.
            connection.execute(
                "UPDATE readiness_runs SET options_json = '[]', reverse_poll = 0, "
                "all_dates_option = 0 "
                "WHERE status != 'open' AND options_json = '1'"
            )
            # Утверждённые до снимка задач — снимок из рабочей копии, пока
            # её не поправили: дальше напоминания не идут за черновиком.
            connection.execute(
                "UPDATE schedule_plans SET approved_tasks_json = tasks_json "
                "WHERE approved_json IS NOT NULL AND approved_tasks_json IS NULL"
            )
            self._sync_service_catalog(connection, assembly_group_chat_id)
            self._restore_office_task(connection)
            self._restore_office_sunday_windows(connection)
            if connection.execute(
                "SELECT 1 FROM catalog_migrations "
                "WHERE name = 'task-difficulty-defaults-v1'"
            ).fetchone() is None:
                for task, difficulty in (
                    ("Пульт", 1), ("Камера", 1), ("Слайды", 2),
                    ("Компьютер", 3),
                ):
                    connection.execute(
                        "UPDATE service_tasks SET difficulty = ? "
                        "WHERE service_id = 'broadcast' AND name = ?",
                        (difficulty, task),
                    )
                connection.execute(
                    "INSERT INTO catalog_migrations (name) "
                    "VALUES ('task-difficulty-defaults-v1')"
                )
            has_super_admin = connection.execute(
                "SELECT 1 FROM super_admins LIMIT 1"
            ).fetchone()
            if has_super_admin is None:
                connection.execute(
                    "INSERT INTO super_admins (telegram_id, created_at) "
                    "VALUES (?, ?)",
                    (super_admin_id, now),
                )
            migrated_reminders = connection.execute(
                "SELECT 1 FROM service_reminder_migrations "
                "WHERE name = 'legacy-reminders'"
            ).fetchone()
            if migrated_reminders is None:
                connection.execute(
                    """
                    INSERT INTO service_reminders (
                        service_id, reminder_days, reminder_time
                    )
                    SELECT services.id, services.reminder_days,
                           services.reminder_time
                    FROM services
                    WHERE NOT EXISTS (
                        SELECT 1 FROM service_reminders
                        WHERE service_reminders.service_id = services.id
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO service_reminder_migrations (name) "
                    "VALUES ('legacy-reminders')"
                )
            self._migrate_to_service_catalog(connection)
            self._migrate_members(connection)
            self._drop_file_telegram_ids(connection)
            self._retain_manual_members(connection)
            self._migrate_service_reminders(connection)
            self._split_plan_title(connection)
            from . import reminder_journal
            reminder_journal.initialize(connection)

    @staticmethod
    def _split_plan_title(connection: sqlite3.Connection) -> None:
        """Однократно: сохранённый заголовок — в два шаблона. Раньше он шёл
        и в первую публикацию, и в обновления; поле {status} заменяется на
        «утверждён» и «обновлён» и больше не поддерживается."""
        if connection.execute(
            "SELECT 1 FROM catalog_migrations WHERE name = 'plan-title-v2'"
        ).fetchone():
            return
        connection.execute(
            "UPDATE readiness_settings SET plan_update_template = "
            "replace(plan_title_template, '{status}', 'обновлён') "
            "WHERE plan_title_template IS NOT NULL "
            "AND plan_update_template IS NULL"
        )
        connection.execute(
            "UPDATE readiness_settings SET plan_title_template = "
            "replace(plan_title_template, '{status}', 'утверждён') "
            "WHERE plan_title_template LIKE '%{status}%'"
        )
        connection.execute(
            "INSERT INTO catalog_migrations (name) VALUES ('plan-title-v2')"
        )

    @staticmethod
    def _drop_file_telegram_ids(connection: sqlite3.Connection) -> None:
        """Однократно снимает Telegram ID, взятые из «Списков».

        Telegram задаётся только в боте. Участник, созданный из «Списков»
        (source='excel'), с Telegram ID без записи о привязке в боте получил
        ID из файла: ID и созданные из него привязки к задачам удаляются.
        """
        if connection.execute(
            "SELECT 1 FROM catalog_migrations WHERE name = 'members-v2'"
        ).fetchone():
            return
        members = connection.execute(
            "SELECT service_id, name, telegram_id FROM service_members "
            "WHERE source = 'excel' AND telegram_id IS NOT NULL"
        ).fetchall()
        for member in members:
            bound_in_bot = connection.execute(
                "SELECT 1 FROM configuration_audit "
                "WHERE service_id = ? AND action IN "
                "('responsible_contact_updated', 'service_member_bound') "
                "AND json_extract(details_json, '$.name') = ? "
                "AND json_extract(details_json, '$.telegram_id') = ?",
                (member["service_id"], member["name"], member["telegram_id"]),
            ).fetchone()
            if bound_in_bot:
                continue
            connection.execute(
                "DELETE FROM responsible_contacts "
                "WHERE service_id = ? AND name = ? AND telegram_id = ?",
                (member["service_id"], member["name"], member["telegram_id"]),
            )
            connection.execute(
                "UPDATE service_members SET telegram_id = NULL, username = '' "
                "WHERE service_id = ? AND name = ?",
                (member["service_id"], member["name"]),
            )
            ServiceRegistry._cleanup_unbound_user_data(
                connection, member["service_id"]
            )
        connection.execute(
            "INSERT INTO catalog_migrations (name) VALUES ('members-v2')"
        )

    @staticmethod
    def _migrate_members(connection: sqlite3.Connection) -> None:
        """Однократно создаёт участников служений из привязок к задачам.

        При разных аккаунтах с одной подписью сохраняем все контакты.
        Без подтверждения нельзя выбирать владельца по времени записи.
        """
        if connection.execute(
            "SELECT 1 FROM catalog_migrations WHERE name = 'members-v1'"
        ).fetchone():
            return
        connection.execute(
            """
            INSERT OR IGNORE INTO service_members (
                service_id, name, telegram_id, username, source, updated_at
            )
            SELECT service_id, name, telegram_id, username, 'legacy',
                   updated_at
            FROM responsible_contacts AS c
            WHERE service_id IN (SELECT id FROM services WHERE archived = 0)
              AND NOT EXISTS (
                  SELECT 1 FROM responsible_contacts AS other
                  WHERE other.service_id=c.service_id AND other.name=c.name
                    AND other.telegram_id != c.telegram_id
              )
            ORDER BY updated_at DESC
            """
        )
        connection.execute(
            "INSERT INTO catalog_migrations (name) VALUES ('members-v1')"
        )

    @staticmethod
    def _sync_service_catalog(
        connection: sqlite3.Connection, assembly_group_chat_id: int
    ) -> None:
        """Переносит каталог служений и задач из файла в БД.

        Названия, синонимы и колонки задаёт файл; включение задач и задачи,
        добавленные суперадмином, хранятся в БД и файлом не перезаписываются.
        Служения, которых нет в каталоге, уходят в архив без удаления данных.
        """
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(services)")
        }
        if "archived" not in columns:
            connection.execute(
                "ALTER TABLE services ADD COLUMN archived INTEGER NOT NULL "
                "DEFAULT 0 CHECK (archived IN (0, 1))"
            )
        if "admin_report_template" not in columns:
            # Шаблон отчёта админам (этап 3.2); NULL — встроенный.
            connection.execute(
                "ALTER TABLE services ADD COLUMN admin_report_template TEXT"
            )
        if "group_thread_id" not in columns:
            # Тема (topic) группового чата; NULL — общая тема.
            connection.execute(
                "ALTER TABLE services ADD COLUMN group_thread_id INTEGER "
                "CHECK (group_thread_id IS NULL OR group_thread_id > 0)"
            )
        poll_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(replacement_polls)")
        }
        if "filled" not in poll_columns:
            # Запрос замены выполнен (этап 3.3): закрытый опрос без замены
            # и запрос без опроса остаются доступны для /change.
            connection.execute(
                "ALTER TABLE replacement_polls ADD COLUMN filled INTEGER "
                "NOT NULL DEFAULT 0 CHECK (filled IN (0, 1))"
            )
            # Запросы, по которым замену уже назначили, — выполнены.
            connection.execute(
                "UPDATE replacement_polls SET filled = 1 WHERE EXISTS ("
                "SELECT 1 FROM service_replacements r "
                "WHERE r.service_id = replacement_polls.service_id "
                "AND r.event_date = replacement_polls.event_date "
                "AND r.task = replacement_polls.task "
                "AND r.old_name = replacement_polls.old_name)"
            )
        schedule_columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(user_reminder_schedules)"
            )
        }
        if "origin" not in schedule_columns:
            # Личные напоминания (отзыв 21.10): «admin» — с текстом админа,
            # пользователь только включает/выключает; «user» — своё, со
            # своим временем и текстом. Свой текст задачи переходит в её
            # правила.
            connection.execute(
                "ALTER TABLE user_reminder_schedules ADD COLUMN origin TEXT "
                "NOT NULL DEFAULT 'admin' CHECK (origin IN ('admin', 'user'))"
            )
            connection.execute(
                "ALTER TABLE user_reminder_schedules ADD COLUMN body TEXT"
            )
            connection.execute(
                "UPDATE user_reminder_schedules SET origin = 'user', body = ("
                "SELECT body FROM user_reminder_texts t WHERE t.id = text_id) "
                "WHERE text_id IN (SELECT id FROM user_reminder_texts "
                "WHERE body IS NOT NULL)"
            )
        if connection.execute(
            "SELECT 1 FROM catalog_migrations WHERE name = 'personal-origin-v2'"
        ).fetchone() is None:
            # Напоминанием админа остаётся только правило по умолчанию
            # («за 1 дн. в 18:00», единственное у задачи, без своего
            # текста); правила, которые человек задавал сам, — свои.
            connection.execute(
                "UPDATE user_reminder_schedules SET origin = 'user' "
                "WHERE origin = 'admin' AND body IS NULL AND ("
                "reminder_days != 1 OR reminder_time != '18:00' OR "
                "(SELECT COUNT(*) FROM user_reminder_schedules other "
                "WHERE other.text_id = user_reminder_schedules.text_id "
                "AND other.origin = 'admin') > 1)"
            )
            # Свой текст задачи — в её правила (если их ещё не скопировали)
            # или, если правил нет, в выключенное своё напоминание.
            connection.execute(
                "UPDATE user_reminder_schedules SET origin = 'user', body = ("
                "SELECT body FROM user_reminder_texts t WHERE t.id = text_id) "
                "WHERE body IS NULL AND text_id IN (SELECT id FROM "
                "user_reminder_texts WHERE body IS NOT NULL)"
            )
            connection.execute(
                "INSERT INTO user_reminder_schedules "
                "(text_id, reminder_days, reminder_time, enabled, origin, body) "
                "SELECT id, 1, '18:00', 0, 'user', body "
                "FROM user_reminder_texts t WHERE body IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM user_reminder_schedules s "
                "WHERE s.text_id = t.id)"
            )
            connection.execute(
                "UPDATE user_reminder_texts SET body = NULL "
                "WHERE body IS NOT NULL"
            )
            connection.execute(
                "INSERT INTO catalog_migrations (name) "
                "VALUES ('personal-origin-v2')"
            )
        for service in SERVICES:
            is_assembly = service.id == "assembly"
            connection.execute(
                """
                INSERT INTO services (
                    id, name, aliases_json, assignment_layout,
                    group_chat_id, enabled
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    aliases_json = excluded.aliases_json,
                    assignment_layout = excluded.assignment_layout,
                    archived = 0
                """,
                (
                    service.id,
                    service.name,
                    json.dumps(service.aliases, ensure_ascii=False),
                    service.assignment_layout,
                    assembly_group_chat_id if is_assembly else None,
                    int(is_assembly),
                ),
            )
            for position, task in enumerate(service.tasks):
                aliases = json.dumps(task.aliases, ensure_ascii=False)
                updated = connection.execute(
                    "UPDATE service_tasks SET position=?, aliases_json=?, source='catalog' "
                    "WHERE service_id=? AND name=?",
                    (position, aliases, service.id, task.name),
                ).rowcount
                if updated > 1:
                    raise ValueError("Неоднозначная задача каталога.")
                if not updated:
                    connection.execute(
                        "INSERT INTO service_tasks (service_id,name,position,enabled,aliases_json,source) "
                        "VALUES (?,?,?,?,?,'catalog')",
                        (service.id, task.name, position, int(task.enabled), aliases),
                    )
            # Задачи, убранные из каталога, удаляются, чтобы не занимать
            # позиции текущих задач (позиция — идентификатор кнопки).
            catalog_names = [task.name for task in service.tasks]
            placeholders = ", ".join("?" for _ in catalog_names) or "''"
            connection.execute(
                "DELETE FROM service_tasks WHERE service_id = ? "
                f"AND source = 'catalog' AND name NOT IN ({placeholders})",
                (service.id, *catalog_names),
            )
            ServiceRegistry._detach_unavailable_reminder_tasks(
                connection, service.id
            )
            # Задачи, добавленные суперадмином, идут после задач каталога;
            # позиции уникальны и служат идентификатором кнопок.
            admin_tasks = connection.execute(
                "SELECT name FROM service_tasks "
                "WHERE service_id = ? AND source = 'admin' "
                "ORDER BY position, name",
                (service.id,),
            ).fetchall()
            for offset, row in enumerate(admin_tasks):
                connection.execute(
                    "UPDATE service_tasks SET position = ? "
                    "WHERE service_id = ? AND name = ?",
                    (len(service.tasks) + offset, service.id, row["name"]),
                )
        catalog_ids = [service.id for service in SERVICES]
        connection.execute(
            "UPDATE services SET archived = 1, enabled = 0 "
            f"WHERE id NOT IN ({', '.join('?' for _ in catalog_ids)})",
            catalog_ids,
        )

    @staticmethod
    def _migrate_to_service_catalog(connection: sqlite3.Connection) -> None:
        """Однократно переводит данные на каталог служений и задач.

        Администраторы «Слайдов» становятся администраторами «Трансляции и
        слайдов»; задачи привязок, личных текстов и шаблонов переименовываются
        в названия каталога по синонимам. Выполняется в общей транзакции
        initialize() и отмечается в catalog_migrations.
        """
        if connection.execute(
            "SELECT 1 FROM catalog_migrations WHERE name = 'catalog-v1'"
        ).fetchone():
            return
        # Упразднённые служения стали задачами других служений: их
        # администраторы, привязки, личные тексты и настройки переносятся.
        merged_services = {
            "slides": ("broadcast", "Слайды"),
            "rehearsal": ("sound", "спевка"),
            "coffee": ("kitchen", "кофе"),
        }
        existing = {
            row["id"] for row in connection.execute("SELECT id FROM services")
        }
        for old_id, (new_id, new_task) in merged_services.items():
            if old_id not in existing or new_id not in existing:
                continue
            connection.execute(
                """
                INSERT OR IGNORE INTO service_admins (
                    service_id, telegram_id, username, display_name, created_by, created_at
                )
                SELECT ?, telegram_id, username, display_name, created_by, created_at
                FROM service_admins WHERE service_id = ?
                """,
                (new_id, old_id),
            )
            for row in connection.execute(
                "SELECT * FROM responsible_contacts WHERE service_id = ?",
                (old_id,),
            ).fetchall():
                _move_contact(connection, row, new_id, new_task)
            for row in connection.execute(
                "SELECT id FROM user_reminder_texts WHERE service_id = ?",
                (old_id,),
            ).fetchall():
                _move_user_text(connection, row["id"], new_id, new_task)
            connection.execute(
                """
                INSERT INTO user_notification_prefs (service_id, actor_id, enabled)
                SELECT ?, actor_id, enabled FROM user_notification_prefs
                WHERE service_id = ?
                ON CONFLICT(actor_id, service_id) DO UPDATE SET
                    enabled = MAX(enabled, excluded.enabled)
                """,
                (new_id, old_id),
            )
        # Строки без задачи раньше получали название служения; в этих
        # служениях так записывались участники «в смене».
        legacy_tasks = {
            ("kitchen", "кухня"): "в смене",
            ("order", "орг. порядка"): "в смене",
        }
        renames: dict[tuple[str, str], str | None] = {}

        def canonical(service_id: str, task: str) -> str | None:
            key = (service_id, task)
            if key not in renames:
                normalized = normalized_name(task)
                target = legacy_tasks.get((service_id, normalized))
                if target is None:
                    target = next(
                        (
                            row["name"]
                            for row in connection.execute(
                                "SELECT name, aliases_json FROM service_tasks "
                                "WHERE service_id = ?",
                                (service_id,),
                            )
                            if normalized in {
                                normalized_name(name)
                                for name in (
                                    row["name"],
                                    *json.loads(row["aliases_json"]),
                                )
                            }
                        ),
                        None,
                    )
                renames[key] = target
            target = renames[key]
            return target if target and target != task else None

        for row in connection.execute(
            "SELECT * FROM responsible_contacts"
        ).fetchall():
            target = canonical(row["service_id"], row["task"])
            if target is not None:
                _move_contact(connection, row, row["service_id"], target)
        for row in connection.execute(
            "SELECT id, service_id, task FROM user_reminder_texts"
        ).fetchall():
            target = canonical(row["service_id"], row["task"])
            if target is not None:
                _move_user_text(connection, row["id"], row["service_id"], target)
        for row in connection.execute(
            "SELECT id, personal_templates_json FROM services "
            "WHERE personal_templates_json IS NOT NULL"
        ).fetchall():
            templates = json.loads(row["personal_templates_json"])
            renamed = {}
            for task, template in templates.items():
                target = canonical(row["id"], task) or task
                # Шаблон под каноническим названием главнее; шаблон под
                # синонимом при конфликте остаётся под своим ключом.
                if target != task and target in templates:
                    renamed[task] = template
                else:
                    renamed[target] = template
            if renamed != templates:
                connection.execute(
                    "UPDATE services SET personal_templates_json = ? "
                    "WHERE id = ?",
                    (json.dumps(renamed, ensure_ascii=False), row["id"]),
                )
        connection.execute(
            "INSERT INTO catalog_migrations (name) VALUES ('catalog-v1')"
        )

    @staticmethod
    def _migrate_service_reminders(
        connection: sqlite3.Connection,
    ) -> None:
        migration_name = "service-reminders-to-group-reminders"
        migrated = connection.execute(
            "SELECT 1 FROM group_reminder_migrations WHERE name = ?",
            (migration_name,),
        ).fetchone()
        if migrated is not None:
            return
        connection.execute("SAVEPOINT group_reminder_migration")
        try:
            rows = connection.execute(
                "SELECT id, service_id, reminder_days, reminder_time "
                "FROM service_reminders "
                "ORDER BY service_id, reminder_days, reminder_time, id"
            ).fetchall()
            deliveries = connection.execute(
                "SELECT service_id, reminder_id, event_date, recipient_key, "
                "delivered_at FROM service_reminder_deliveries"
            ).fetchall()
            migrated_ids: dict[int, int] = {}
            new_ids_by_schedule: dict[tuple[str, int, str], int] = {}
            for row in connection.execute(
                "SELECT id, service_id, reminder_days, reminder_time "
                "FROM group_reminders WHERE task IS NULL ORDER BY id"
            ):
                schedule_key = (
                    row["service_id"],
                    row["reminder_days"],
                    row["reminder_time"],
                )
                new_ids_by_schedule.setdefault(schedule_key, row["id"])
            for row in rows:
                schedule_key = (
                    row["service_id"],
                    row["reminder_days"],
                    row["reminder_time"],
                )
                new_id = new_ids_by_schedule.get(schedule_key)
                if new_id is None:
                    cursor = connection.execute(
                        "INSERT INTO group_reminders "
                        "(service_id, body, reminder_days, reminder_time, "
                        "enabled) VALUES (?, NULL, ?, ?, 1)",
                        schedule_key,
                    )
                    new_id = cursor.lastrowid
                    new_ids_by_schedule[schedule_key] = new_id
                migrated_ids[row["id"]] = new_id
                connection.execute(
                    "INSERT OR IGNORE INTO group_reminder_legacy_ids "
                    "(legacy_id, reminder_id) VALUES (?, ?)",
                    (row["id"], new_id),
                )
            for delivery in deliveries:
                new_id = migrated_ids.get(delivery["reminder_id"])
                if new_id is None:
                    continue
                connection.execute(
                    "INSERT OR IGNORE INTO group_reminder_deliveries "
                    "(reminder_id, event_date, recipient_key, delivered_at) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        new_id,
                        delivery["event_date"],
                        delivery["recipient_key"],
                        delivery["delivered_at"],
                    ),
                )
            connection.execute(
                "INSERT OR IGNORE INTO group_reminder_migrations (name) "
                "VALUES (?)",
                (migration_name,),
            )
            connection.execute("RELEASE SAVEPOINT group_reminder_migration")
        except Exception:
            connection.execute(
                "ROLLBACK TO SAVEPOINT group_reminder_migration"
            )
            connection.execute("RELEASE SAVEPOINT group_reminder_migration")
            raise

    def next_share_request_id(self) -> int:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT next_value FROM runtime_counters "
                "WHERE name = 'telegram_share_request_id'"
            ).fetchone()
            if row is None or row["next_value"] == 0:
                raise ValueError(
                    "Исчерпан счётчик запросов выбора Telegram."
                )
            request_id = row["next_value"]
            if request_id == 2**31 - 1:
                connection.execute(
                    "UPDATE runtime_counters SET next_value = 0 "
                    "WHERE name = 'telegram_share_request_id'"
                )
            else:
                connection.execute(
                    "UPDATE runtime_counters SET next_value = ? "
                    "WHERE name = 'telegram_share_request_id'",
                    (request_id + 1,),
                )
        return request_id

    def _ensure_private_database_file(self, path: Path | None = None) -> None:
        path = self.path if path is None else path
        try:
            fd = os.open(
                path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
            )
        except FileExistsError:
            file_stat = path.lstat()
            if (
                not stat.S_ISREG(file_stat.st_mode)
                or file_stat.st_uid != os.geteuid()
                or stat.S_IMODE(file_stat.st_mode) != 0o600
            ):
                raise PermissionError(
                    f"База данных должна быть обычным файлом владельца "
                    f"с правами 600: {path}"
                )
        else:
            os.close(fd)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, factory=_RegistryConnection)
        connection.row_factory = sqlite3.Row
        # Capability marker for the compatibility trigger. Older binaries
        # execute a destructive name-based DELETE unconditionally at startup.
        connection.create_function("reminder_contact_ids_v1", 0, lambda: 1)
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def _connection(self, *, notify: bool = True, actor=None, origin=None):
        """notify=False — запись, от которой не зависят задачи планировщика
        (голоса в опросе): без резервной копии и пересборки задач."""
        connection = self._connect()
        changed = False
        try:
            connection.projected = bool(connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='identity_projection'"
            ).fetchone())
            with connection:
                yield connection
                if connection.projected and connection.total_changes:
                    # An accepted MAX receipt commits immediately, even when
                    # the subsequent cursor update has nothing left to do.
                    if not connection.in_transaction:
                        connection.execute("BEGIN IMMEDIATE")
                    from .identity_sync import sync
                    sync(connection, actor=actor or connection.audit_actor,
                         origin=origin or connection.audit_action)
            changed = connection.total_changes > 0
        finally:
            connection.close()
        if notify and changed and self.on_change is not None:
            self.on_change()

    def list_services(self, *, connection=None) -> list[dict]:
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            rows = connection.execute(
                "SELECT id, name, aliases_json, assignment_layout, "
                "(SELECT chat_id FROM max_group_chats WHERE service_id=services.id) AS max_chat_id, "
                "(SELECT title FROM max_group_chats WHERE service_id=services.id) AS max_chat_title, "
                "group_chat_id, group_thread_id, enabled, reminder_days, "
                "reminder_time, group_template, personal_templates_json, "
                "group_reminder_ttl_hours, admin_report_template, schedule_publication_format, "
                "schedule_publication_show_changes, schedule_publication_update, schedule_publication_switch "
                "FROM services WHERE archived = 0 ORDER BY id"
            ).fetchall()
            reminders = connection.execute(
                "SELECT id, service_id, body, reminder_days, reminder_time, "
                "enabled, created_at, task, active_from, active_until, ttl_hours "
                "FROM group_reminders "
                "ORDER BY service_id, reminder_days, reminder_time, id"
            ).fetchall()
        reminders_by_service: dict[str, list[dict]] = {}
        for reminder in reminders:
            reminders_by_service.setdefault(reminder["service_id"], []).append(
                {
                    "id": reminder["id"],
                    "service_id": reminder["service_id"],
                    "body": reminder["body"],
                    "reminder_days": reminder["reminder_days"],
                    "reminder_time": reminder["reminder_time"],
                    "enabled": bool(reminder["enabled"]),
                    "created_at": reminder["created_at"],
                    "task": reminder["task"],
                    "active_from": reminder["active_from"],
                    "active_until": reminder["active_until"],
                    "ttl_hours": reminder["ttl_hours"],
                }
            )
        services = []
        for row in rows:
            group_reminders = reminders_by_service.get(row["id"], [])
            services.append({
                **dict(row),
                "aliases": json.loads(row["aliases_json"]),
                "group_reminders": group_reminders,
                # Compatibility alias; both keys use the canonical table.
                "reminders": group_reminders,
                "enabled": bool(row["enabled"]),
                "schedule_publication_show_changes": bool(row["schedule_publication_show_changes"]),
                "personal_templates": (
                    json.loads(row["personal_templates_json"])
                    if row["personal_templates_json"]
                    else {}
                ),
            })
        return services

    def get_service(self, service_id: str) -> dict | None:
        return next(
            (
                service
                for service in self.list_services()
                if service["id"] == service_id
            ),
            None,
        )

    def set_schedule_publication_format(
        self, actor_id: int, service_id: str, mode: str, *, connection=None,
    ) -> None:
        _validate_positive_id(actor_id, "actor_id")
        if mode not in {"text", "png"}:
            raise ValueError("Неизвестный вид отправки графика.")
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            connection.execute(
                "UPDATE services SET schedule_publication_format = ? WHERE id = ?",
                (mode, service_id),
            )
            self._audit(connection, actor_id, "schedule_publication_format", service_id,
                        {"format": mode})

    def set_schedule_publication_show_changes(
        self, actor_id: int, service_id: str, enabled: bool, *, connection=None,
    ) -> None:
        _validate_positive_id(actor_id, "actor_id")
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            cursor = connection.execute(
                "UPDATE services SET schedule_publication_show_changes = ? "
                "WHERE id = ? AND schedule_publication_show_changes != ?",
                (enabled, service_id, enabled),
            )
            if cursor.rowcount:
                self._audit(connection, actor_id, "schedule_publication_show_changes", service_id,
                            {"enabled": enabled})

    def set_schedule_publication_policy(
        self, actor_id: int, service_id: str, setting: str, value: str, *, connection=None,
    ) -> None:
        _validate_positive_id(actor_id, "actor_id")
        allowed = {"update": {"edit", "new"}, "switch": {"replace", "add"}}
        if value not in allowed.get(setting, ()):
            raise ValueError("Неизвестный способ обновления графика.")
        column = f"schedule_publication_{setting}"
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            cursor = connection.execute(
                f"UPDATE services SET {column} = ? WHERE id = ? AND {column} != ?",
                (value, service_id, value),
            )
            if cursor.rowcount:
                self._audit(connection, actor_id, column, service_id, {"value": value})

    @contextmanager
    def _task_snapshot(self, connection):
        with nullcontext(connection) if connection is not None else self._connection() as db:
            if db.in_transaction:
                yield db
                return
            db.execute("BEGIN")
            try:
                yield db
            finally:
                db.rollback()

    def list_service_tasks(self, service_id: str, *, connection=None, include_ids=False) -> list[dict]:
        """Задачи в порядке показа, включая выключенные для настройки."""
        with self._task_snapshot(connection) as connection:
            relational = registry_relations.ready(connection)
            column = "issue_id" if relational else "name"
            if include_ids and not relational:
                raise ValueError("Справочник задач ещё не готов.")
            rows = connection.execute(
                f"SELECT {column} AS task_key, name, position, enabled, aliases_json, source, "
                "people_needed, people_max, day_offset, same_week, difficulty, "
                "show_schedule_label "
                "FROM service_tasks WHERE service_id = ? "
                "ORDER BY position, name",
                (service_id,),
            ).fetchall()
            dependencies = registry_relations.dependencies(connection, service_id, relational)
        return sort_tasks_for_display([
            {
                "name": row["name"],
                "position": row["position"],
                "enabled": bool(row["enabled"]),
                "aliases": json.loads(row["aliases_json"]),
                "source": row["source"],
                "people_needed": row["people_needed"],
                # NULL — ровно people_needed.
                "people_max": max(
                    row["people_max"] or row["people_needed"],
                    row["people_needed"],
                ),
                # Свой день задачи; None — дни служения раздела «📅 График».
                "day_offset": row["day_offset"],
                "same_week": bool(row["same_week"]),
                "difficulty": row["difficulty"],
                "show_schedule_label": bool(row["show_schedule_label"]),
                **({"key": str(row["task_key"])} if include_ids else {}),
                **dependencies.get(row["task_key"], {"requires_any": []}),
            }
            for row in rows
        ], service_id, name=lambda task: task["name"])

    def plan_tasks(self, service_id: str, *, connection=None) -> list[dict]:
        """Задачи графика: включённые задачи служения; у служения без задач
        (Уборка, Книги) — одна задача с названием служения и «Нужно людей»
        из настроек раздела «📅 График»."""
        tasks = self.list_service_tasks(service_id, connection=connection)
        # Распределение сохраняет прежний порядок каталога/добавления.
        tasks = sorted(tasks, key=lambda task: task["position"])
        if tasks:
            return [
                {
                    "name": task["name"], "needed": task["people_needed"],
                    "max": task["people_max"], "position": str(task["position"]),
                    "implicit": False, "day": task["day_offset"],
                    "difficulty": task["difficulty"],
                    **dependency_fields(task),
                }
                for task in tasks if task["enabled"]
            ]
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            service = connection.execute(
                "SELECT name FROM services WHERE id = ? AND archived = 0", (service_id,),
            ).fetchone()
            if service is None:
                return []
            settings = self.get_readiness_settings(service_id, connection=connection)
        return [{
            "name": service["name"], "needed": settings["people_needed"],
            "max": settings["people_max"] or settings["people_needed"],
            "position": "s", "implicit": True, "day": None,
            "difficulty": 1,
        }]

    def service_catalog(self) -> tuple[ServiceDefinition, ...]:
        """Каталог из файла с задачами в состоянии из БД (для парсера)."""
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT service_id, name, enabled, aliases_json "
                "FROM service_tasks ORDER BY service_id, position, name"
            ).fetchall()
        tasks: dict[str, list[ServiceTask]] = {}
        for row in rows:
            tasks.setdefault(row["service_id"], []).append(
                ServiceTask(
                    row["name"],
                    tuple(json.loads(row["aliases_json"])),
                    bool(row["enabled"]),
                )
            )
        return tuple(
            replace(service, tasks=tuple(tasks.get(service.id, ())))
            for service in SERVICES
        )

    @staticmethod
    def _detach_unavailable_reminder_tasks(
        connection: sqlite3.Connection, service_id: str
    ) -> None:
        """Напоминание задачи, которой больше нет (или она выключена),
        выключается и становится общим: иначе оно не отправлялось бы, а
        админ получал бы ⚠️ на каждую дату."""
        connection.execute(
            "UPDATE group_reminders SET task = NULL, enabled = 0 "
            "WHERE service_id = ? AND task IS NOT NULL AND task NOT IN ("
            "SELECT name FROM service_tasks WHERE service_id = ? "
            "AND enabled = 1)",
            (service_id, service_id),
        )

    def set_service_task_enabled(
        self, actor_id: int, service_id: str, task: str, enabled: bool, *, connection=None, issue_id=None) -> None:
        _validate_positive_id(actor_id, "actor_id")
        if not isinstance(enabled, bool):
            raise ValueError("enabled должен быть логическим значением")
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            column, key = registry_relations.task_key(connection, service_id, task, issue_id)
            if not enabled:
                self._guard_dependency_setting(connection, service_id, task)
            cursor = connection.execute(
                "UPDATE service_tasks SET enabled = ? "
                f"WHERE service_id = ? AND {column} = ?",
                (int(enabled), service_id, key),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"Задача «{task}» не найдена.")
            self._detach_unavailable_reminder_tasks(connection, service_id)
            self._audit(
                connection, actor_id, "service_task_updated", service_id,
                {"task": task, "enabled": enabled},
            )

    def set_service_task_people_needed(
        self, actor_id: int, service_id: str, task: str, count: int,
        maximum: int | None = None, *, connection=None, issue_id=None) -> None:
        """«👥 Нужно людей» в задаче для распределения графика (этап 5.4):
        минимум и, если больше, максимум на одно воскресенье. Доступно
        суперадмину и админу служения."""
        _validate_positive_id(actor_id, "actor_id")
        maximum = count if maximum is None else maximum
        for value in (count, maximum):
            if not isinstance(value, int) or isinstance(value, bool):
                raise ValueError("Нужно людей: число.")
        if not 1 <= count <= 5 or not count <= maximum <= 6:
            raise ValueError("Нужно людей: от 1 до 5, максимум — до 6.")
        stored_max = maximum if maximum > count else None
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            if not connection.in_transaction:
                connection.execute("BEGIN IMMEDIATE")
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            column, key = registry_relations.task_key(connection, service_id, task, issue_id)
            if count != 1 or maximum != 1:
                self._guard_dependency_setting(connection, service_id, task, duty_only=True)
            cursor = connection.execute(
                "UPDATE service_tasks SET people_needed = ?, people_max = ? "
                f"WHERE service_id = ? AND {column} = ? "
                "AND (people_needed != ? OR people_max IS NOT ?)",
                (count, stored_max, service_id, key, count, stored_max),
            )
            if cursor.rowcount == 0:
                exists = connection.execute(
                    "SELECT 1 FROM service_tasks "
                    f"WHERE service_id = ? AND {column} = ?",
                    (service_id, key),
                ).fetchone()
                if exists is None:
                    raise ValueError(f"Задача «{task}» не найдена.")
                return
            now = _utc_now()
            for row in connection.execute(
                "SELECT month, tasks_json FROM schedule_plans WHERE service_id=? AND month>=?",
                (service_id, _current_month()),
            ).fetchall():
                tasks = json.loads(row["tasks_json"])
                saved = next((item for item in tasks if item["name"] == task), None)
                if saved is None or (saved.get("needed"), saved.get("max")) == (count, maximum):
                    continue
                saved.update(needed=count, max=maximum)
                connection.execute(
                    "UPDATE schedule_plans SET tasks_json=?, updated_at=? WHERE service_id=? AND month=?",
                    (json.dumps(tasks, ensure_ascii=False), now, service_id, row["month"]),
                )
            self._audit(
                connection, actor_id, "service_task_updated", service_id,
                {"task": task, "people_needed": count, "people_max": maximum},
            )

    def set_service_task_difficulty(
        self, actor_id: int, service_id: str, task: str, difficulty: int, *, connection=None, issue_id=None) -> None:
        """Настраивает вес повторных назначений задачи (1–3)."""
        _validate_positive_id(actor_id, "actor_id")
        if (
            isinstance(difficulty, bool)
            or not isinstance(difficulty, int)
            or difficulty not in {1, 2, 3}
        ):
            raise ValueError("Сложность задачи должна быть от 1 до 3.")
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            column, key = registry_relations.task_key(connection, service_id, task, issue_id)
            cursor = connection.execute(
                "UPDATE service_tasks SET difficulty = ? "
                f"WHERE service_id = ? AND {column} = ? AND difficulty != ?",
                (difficulty, service_id, key, difficulty),
            )
            if cursor.rowcount == 0:
                exists = connection.execute(
                    "SELECT 1 FROM service_tasks "
                    f"WHERE service_id = ? AND {column} = ?",
                    (service_id, key),
                ).fetchone()
                if exists is None:
                    raise ValueError(f"Задача «{task}» не найдена.")
                return
            self._audit(
                connection, actor_id, "service_task_updated", service_id,
                {"task": task, "difficulty": difficulty},
            )

    def set_service_task_schedule_label(
        self, actor_id: int, service_id: str, task: str, show: bool, *, connection=None, issue_id=None) -> None:
        """Подпись задачи в графике, групповых и заголовке личного напоминания."""
        _validate_positive_id(actor_id, "actor_id")
        if not isinstance(show, bool):
            raise ValueError("Для подписи задачи выберите «да» или «нет».")
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            column, key = registry_relations.task_key(connection, service_id, task, issue_id)
            cursor = connection.execute(
                "UPDATE service_tasks SET show_schedule_label = ? "
                f"WHERE service_id = ? AND {column} = ?",
                (show, service_id, key),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"Задача «{task}» не найдена.")
            self._audit(
                connection, actor_id, "service_task_updated", service_id,
                {"task": task, "show_schedule_label": show},
            )

    def set_service_task_window(
        self, actor_id: int, service_id: str, task: str, start: int, end: int,
    ) -> None:
        """A single task shares its execution window with the service."""
        with self._connection() as connection:
            tasks = self.list_service_tasks(service_id, connection=connection)
            if len(tasks) != 1 or tasks[0]["name"] != task:
                raise ValueError("Период доступен для единственной задачи служения.")
            self.set_readiness_settings(
                actor_id, service_id, connection=connection, day_from=start, day_to=end,
            )
            self.set_service_task_day(
                actor_id, service_id, task, None, connection=connection,
                restore_window=False, update_approved=False,
            )
            for row in connection.execute(
                "SELECT month, tasks_json FROM schedule_plans WHERE service_id=? AND month>=?",
                (service_id, _current_month()),
            ).fetchall():
                saved_tasks = json.loads(row["tasks_json"])
                if len(saved_tasks) != 1 or saved_tasks[0]["name"] != task:
                    continue
                saved = saved_tasks[0]
                saved["day"] = None
                saved.pop("window_backup", None)
                if (start, end) == (0, 0):
                    saved.pop("window", None)
                else:
                    saved["window"] = [start, end]
                if start:
                    saved["default_day"] = start
                else:
                    saved.pop("default_day", None)
                connection.execute(
                    "UPDATE schedule_plans SET tasks_json=?, updated_at=? WHERE service_id=? AND month=?",
                    (json.dumps(saved_tasks, ensure_ascii=False), _utc_now(), service_id, row["month"]),
                )
            self._mark_days_changed(connection, service_id)

    def set_service_task_day(
        self, actor_id: int, service_id: str, task: str, offset: int | None,
        *, connection=None, issue_id=None, restore_window: bool = True, update_approved: bool = True,
    ) -> None:
        """Свой день задачи (решение 12): сдвиг от воскресенья графика
        (спевка — вс −4, ср); None — дни служения раздела «📅 График».
        График показывается по неделям; день переносится в графики текущего
        и будущих месяцев, утверждённые публикуются заново."""
        _validate_positive_id(actor_id, "actor_id")
        if offset is not None and (
            isinstance(offset, bool) or not isinstance(offset, int)
            or not -6 <= offset <= 6
        ):
            raise ValueError("День задачи: от вс −6 до вс +6.")
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            column, key = registry_relations.task_key(connection, service_id, task, issue_id)
            if offset != 0:
                self._guard_dependency_setting(connection, service_id, task)
            row = connection.execute(
                "SELECT day_offset FROM service_tasks "
                f"WHERE service_id = ? AND {column} = ?",
                (service_id, key),
            ).fetchone()
            if row is None:
                raise ValueError(f"Задача «{task}» не найдена.")
            if row["day_offset"] == offset:
                return
            connection.execute(
                "UPDATE service_tasks SET day_offset = ? "
                f"WHERE service_id = ? AND {column} = ?",
                (offset, service_id, key),
            )
            plans = connection.execute(
                "SELECT month, tasks_json, approved_tasks_json "
                "FROM schedule_plans WHERE service_id = ? AND month >= ?",
                (service_id, _current_month()),
            ).fetchall()

            def moved(raw):
                # Задачи с новым днём; None — задачи нет (или нет снимка).
                items = json.loads(raw) if raw else []
                if not any(item["name"] == task for item in items):
                    return None
                for item in items:
                    if item["name"] == task:
                        item["day"] = offset
                        if offset is not None and "window" in item:
                            item["window_backup"] = item.pop("window")
                        elif offset is None and "window_backup" in item:
                            previous_window = item.pop("window_backup")
                            if restore_window:
                                item["window"] = previous_window
                return json.dumps(items, ensure_ascii=False)

            for plan in plans:
                tasks = moved(plan["tasks_json"])
                # Утверждённый график с этой задачей — опубликовать заново,
                # день — и в утверждённых задачах (напоминания как в
                # публикации), даже если в черновике её уже нет; графики
                # без неё не меняются.
                approved = moved(plan["approved_tasks_json"]) if update_approved else None
                if tasks is None and approved is None:
                    continue
                connection.execute(
                    "UPDATE schedule_plans "
                    "SET tasks_json = COALESCE(?, tasks_json), updated_at = ?, "
                    "approved_tasks_json = COALESCE(?, approved_tasks_json), "
                    "republish = CASE WHEN approved_json IS NOT NULL THEN 1 "
                    "ELSE republish END "
                    "WHERE service_id = ? AND month = ?",
                    (tasks, _utc_now(), approved, service_id, plan["month"]),
                )
            self._audit(
                connection, actor_id, "service_task_updated", service_id,
                {"task": task, "day_offset": offset},
            )

    def set_service_task_same_week(
        self, actor_id: int, service_id: str, task: str, flag: bool, *, issue_id=None,
    ) -> None:
        """«🔗 В одну неделю»: отмеченные задачи служения один человек
        берёт вместе (у кого они есть; личная настройка главнее)."""
        _validate_positive_id(actor_id, "actor_id")
        if not isinstance(flag, bool):
            raise ValueError("Отметка — логическое значение.")
        with self._connection() as connection:
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            column, key = registry_relations.task_key(connection, service_id, task, issue_id)
            if flag:
                self._guard_dependency_setting(connection, service_id, task)
            cursor = connection.execute(
                "UPDATE service_tasks SET same_week = ? "
                f"WHERE service_id = ? AND {column} = ?",
                (int(flag), service_id, key),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"Задача «{task}» не найдена.")
            self._audit(
                connection, actor_id, "service_task_updated", service_id,
                {"task": task, "same_week": flag},
            )

    @staticmethod
    def _guard_dependency_setting(connection, service_id, task, *, duty_only=False):
        for row in connection.execute(
            "SELECT task, anchors_json FROM service_task_dependencies WHERE service_id=?",
            (service_id,),
        ):
            if task == row["task"] or (
                not duty_only and task in json.loads(row["anchors_json"])
            ):
                raise ValueError(
                    "Сначала уберите связь дополнительной обязанности в карточке задачи."
                )

    def set_task_dependency(
        self, actor_id: int, service_id: str, task: str, anchors: list[str],
        *, mode: str | None = None, replace_duty: str | None = None,
        expected_dependency: tuple | None = None, connection=None) -> None:
        _validate_positive_id(actor_id, "actor_id")
        if mode not in (None, "preferred", "required"):
            raise ValueError("Выберите режим связи задач.")
        if not isinstance(anchors, list) or not all(isinstance(a, str) for a in anchors):
            raise ValueError("Выберите основные задачи из списка.")
        anchors = list(dict.fromkeys(anchors))
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            if not connection.in_transaction:
                connection.execute("BEGIN IMMEDIATE")
            self._require_service_editor(connection, actor_id, service_id)
            migrated = task_key_migration.migrated(connection)
            column = "issue_id" if migrated else "name"
            duty_column = "issue_id" if migrated else "task"
            rows = connection.execute(
                f"SELECT {column} AS task_key, name, enabled, day_offset FROM service_tasks WHERE service_id=?",
                (service_id,),
            ).fetchall()
            available = {row["name"]: row for row in rows}
            if len(available) != len(rows) or any(row["task_key"] is None for row in rows):
                raise ValueError("Не удалось однозначно определить задачи. Проверьте справочник.")
            if task not in available or any(a not in available for a in anchors):
                raise ValueError("Задача больше не существует.")
            existing = connection.execute(
                f"SELECT {duty_column} AS duty_key, task, anchors_json, dependency_mode FROM service_task_dependencies "
                "WHERE service_id=?",
                (service_id,),
            ).fetchall()
            previous = (
                existing[0]["task"], tuple(json.loads(existing[0]["anchors_json"])),
                existing[0]["dependency_mode"],
            ) if existing else ()
            key = available[task]["task_key"]
            if (len(existing) > 1
                    or (existing and (previous[0] not in available
                                      or existing[0]["duty_key"] != available[previous[0]]["task_key"]))
                    or (expected_dependency is not None and previous != expected_dependency)
                    or (replace_duty is not None and (
                        not previous or previous[0] != replace_duty or not anchors
                    ))):
                raise ValueError("Связь задач изменилась. Откройте настройки заново.")
            if anchors:
                if previous and previous[0] != task and replace_duty is None:
                    raise ValueError("В служении пока поддерживается одна дополнительная обязанность.")
                if task in anchors:
                    raise ValueError("Задача не может зависеть от самой себя.")
                if any(not available[a]["enabled"] for a in [task, *anchors]):
                    raise ValueError("Сначала включите выбранные задачи.")
                if any(available[a]["day_offset"] not in (None, 0) for a in [task, *anchors]):
                    raise ValueError("Дополнительная обязанность и смена должны быть в воскресенье.")
                if previous:
                    if mode is None:
                        mode = previous[2]
                    connection.execute(
                        f"DELETE FROM service_task_dependencies WHERE service_id=? AND {duty_column}=?",
                        (service_id, existing[0]["duty_key"]),
                    )
                values = (service_id, task, json.dumps(anchors, ensure_ascii=False), mode)
                if migrated:
                    connection.execute(
                        "INSERT INTO service_task_dependencies "
                        "(service_id,task,anchors_json,dependency_mode,issue_id) "
                        "VALUES (?,?,?,?,?)", (*values, key),
                    )
                else:
                    connection.execute(
                        "INSERT INTO service_task_dependencies "
                        "(service_id,task,anchors_json,dependency_mode) VALUES (?,?,?,?)", values,
                    )
                connection.execute(
                    "UPDATE service_tasks SET people_needed=1, people_max=1, "
                    f"day_offset=0, same_week=0 WHERE service_id=? AND {column}=?",
                    (service_id, key),
                )
                for anchor in anchors:
                    connection.execute(
                        "UPDATE service_tasks SET day_offset=0, same_week=0 "
                        f"WHERE service_id=? AND {column}=?", (service_id, available[anchor]["task_key"]),
                    )
            else:
                connection.execute(
                    f"DELETE FROM service_task_dependencies WHERE service_id=? AND {duty_column}=?",
                    (service_id, key),
                )
            current_tasks = {
                item["name"]: item
                for item in self.plan_tasks(service_id, connection=connection)
            }
            for row in connection.execute(
                "SELECT month, tasks_json FROM schedule_plans "
                "WHERE service_id=? AND month>=?",
                (service_id, date.today().strftime("%Y-%m")),
            ).fetchall():
                snapshot = json.loads(row["tasks_json"])
                days_changed = False
                for item in snapshot:
                    item.pop("requires_any", None)
                    item.pop("dependency_mode", None)
                    current = current_tasks.get(item["name"])
                    if current:
                        item.update(dependency_fields(current))
                    if current and item["name"] in [task, *anchors]:
                        days_changed |= item.get("day") != current["day"]
                        item.update(day=current["day"], needed=current["needed"],
                                    max=current["max"])
                connection.execute(
                    "UPDATE schedule_plans SET tasks_json=?, updated_at=?, "
                    "republish=CASE WHEN approved_json IS NOT NULL AND ? THEN 1 ELSE republish END "
                    "WHERE service_id=? AND month=?",
                    (json.dumps(snapshot, ensure_ascii=False), _utc_now(), days_changed,
                     service_id, row["month"]),
                )
            self._audit(connection, actor_id, "task_dependency", service_id,
                        {"task": task, "anchors": anchors, "mode": mode,
                         "replace_duty": replace_duty})

    @staticmethod
    def _former_roster_keys(people, slots, *, one_off=(), exceptions=()):
        """Resolve saved keys for existing slots only, without guessing between namesakes."""
        current = {value for person in people for value in (person["key"], person["name"])}
        aliases = {}
        owners = {}
        for person in people:
            if not person.get("in_roster") or not person.get("telegram_id"):
                continue
            for account in (person["telegram_id"], *person.get("previous_telegram_ids", ())):
                owners[account] = person
                old = f"{person['name']} · {account}"
                if old not in current:
                    aliases[old] = person["key"]
        # A plain key can identify the same person in the team and its extra
        # duty. Its saved account applies only to that approved day's slots.
        saved = {}
        for item in one_off:
            saved.setdefault((item["sunday"], item["key"]), set()).add(item["telegram_id"])
        for issue in exceptions:
            saved.setdefault((issue["day"], issue["person"]), set()).add(issue["telegram_id"])
        result = {}
        for day, assigned in slots.items():
            for task, keys in assigned.items():
                for key in keys:
                    accounts = saved.get((day, key))
                    if accounts:
                        owner = owners.get(next(iter(accounts))) if len(accounts) == 1 else None
                        if (owner and key != owner["key"]
                                and key in (owner["name"], f"{owner['name']} · {next(iter(accounts))}")):
                            result[day, task, key] = owner["key"]
                    elif key in aliases:
                        result[day, task, key] = aliases[key]
        return result

    def _approved_dependency_context(self, service_id, month, people, *, connection, effective=False):
        """Only the account that held the approved assignment can keep its exception."""
        with nullcontext(connection) if connection is not None else self._connection(notify=False) as db:
            row = db.execute(
                "SELECT approved_exceptions_json, approved_json, approved_one_off_json "
                "FROM schedule_plans WHERE service_id=? AND month=? "
                "AND approved_json IS NOT NULL", (service_id, month),
            ).fetchone()
        if not row:
            return [], {}
        exceptions = json.loads(row["approved_exceptions_json"] or "[]")
        aliases = {} if effective else self._former_roster_keys(
            people, json.loads(row["approved_json"]), one_off=json.loads(row["approved_one_off_json"] or "[]"),
            exceptions=exceptions,
        )
        accounts = {p["key"]: p["telegram_id"] for p in people if p["in_roster"]}
        by_id = {p["telegram_id"]: p for p in people if p["in_roster"] and p["telegram_id"]}
        for person in people:
            if person["in_roster"] and person["telegram_id"]:
                for prior in person.get("previous_telegram_ids", ()):
                    by_id.setdefault(prior, person)
        approved = []
        for issue in exceptions:
            account = issue.pop("telegram_id")
            owner = by_id.get(account)
            if owner and (effective or issue["person"] in (owner["name"], f"{owner['name']} · {account}")):
                # Effective assignments use today's roster keys, including
                # disambiguation added after the original approval.
                account = owner["telegram_id"]
                issue["person"] = owner["key"]
            if issue["person"] in accounts and accounts[issue["person"]] == account:
                approved.append(issue)
        return approved, aliases

    def task_assignment_warnings(
        self, service_id: str, slots: dict, *, tasks: list[dict] | None = None,
        complete: bool = False, month: str | None = None, days: dict | None = None,
        connection=None, approved_slot_days: dict | None = None,
        excel_roster_changes: Sequence[dict] = (), editor_override: bool = False,
        reuse_approved: bool = True, exception_snapshot: list[dict] | None = None,
        previous_draft: dict | None = None,
    ) -> list[str]:
        if tasks is None:
            tasks = self.plan_tasks(service_id, connection=connection)
            if month:
                stored = self.get_schedule_plan(service_id, month, connection=connection)
                if stored:
                    exclusions = {t["name"]: t["skip_dates"] for t in stored["tasks"] if t.get("skip_dates")}
                    if exclusions:
                        tasks = [{**t, "skip_dates": exclusions.get(t["name"], [])} for t in tasks]
        if any(t.get("skip_dates") for t in tasks):
            from .task_calendar import check_slots
            check_slots(tasks, slots)
        if not dependent_tasks(tasks):
            return []
        people = self.readiness_people(service_id, connection=connection)
        skills = {person["key"]: set(person["tasks"]) for person in people}
        for person in people:
            if sum(other["name"] == person["name"] for other in people) == 1:
                skills.setdefault(person["name"], set()).update(person["tasks"])
        for change in excel_roster_changes:
            if change["kind"] == "assignment":
                skills.setdefault(change["key"], set()).add(change["task"])
        approved = []
        aliases = {}
        check_slots = slots
        if month and reuse_approved and not editor_override:
            approved, aliases = self._approved_dependency_context(service_id, month, people, connection=connection)
            if aliases:
                # Keep the original keys for the day overrides and frozen offsets below.
                def resolved(schedule):
                    return {
                        day: {task: [aliases.get((day, task, key), key) for key in keys]
                              for task, keys in assigned.items()}
                        for day, assigned in schedule.items()
                    }
                check_slots = resolved(slots)
                if previous_draft is not None:
                    previous_draft = resolved(previous_draft)
        accounts = {p["key"]: p["telegram_id"] for p in people if p["in_roster"]}
        deferred = []
        if previous_draft is not None and not complete:
            deferred = self._draft_edit_issues(tasks, previous_draft, check_slots, skills, approved)

        def accept_exception(issue):
            if issue in deferred:
                return True
            # A matching name alone cannot authorize a different account. Only
            # violations still present in this approval survive into the next.
            if issue["person"] not in accounts:
                return False
            if not editor_override and issue not in approved:
                return False
            if exception_snapshot is not None:
                # Persist the spelling that is actually in approved_json, so a
                # second approval can still recover the original account.
                day = issue["day"]
                task = issue["roles"][0] if issue["kind"] == "overlap" else issue["task"]
                key = next((raw for raw in slots[day][task]
                            if aliases.get((day, task, raw), raw) == issue["person"]), issue["person"])
                exception_snapshot.append({**issue, "person": key, "telegram_id": accounts[issue["person"]]})
            return True

        errors, warnings = assignment_issues(
            tasks, check_slots, skills, complete=complete, editor_override=editor_override,
            accept_exception=accept_exception,
        )
        if complete and month:
            first = date.fromisoformat(month + "-01")
            sunday = first + timedelta(days=(6 - first.weekday()) % 7)
            while sunday.month == first.month:
                if sunday.isoformat() not in slots:
                    warnings.append(f"{sunday:%d.%m.%Y}: обязательная смена отсутствует.")
                sunday += timedelta(days=7)
        for day, assigned in slots.items():
            for duty, anchors in dependent_tasks(tasks).items():
                if date.fromisoformat(day).weekday() != 6:
                    errors.append(f"{day}: дополнительная обязанность требуется в воскресенье.")
                for task in (duty, *anchors):
                    metadata = next((item for item in tasks if item["name"] == task), {})
                    if metadata.get("day") not in (None, 0):
                        errors.append(f"{day} · {task}: обязанность и смена должны быть в воскресенье.")
                    for person in assigned.get(task, []):
                        overrides = (days or {}).get(day, {})
                        frozen = (approved_slot_days or {}).get(day, {}).get(task, {})
                        if (overrides.get(f"{person}\x1f{task}", overrides.get(person, 0))
                                or frozen.get(person, 0)):
                            errors.append(f"{day} · {task}: обязанность и смена должны быть в воскресенье.")
        if errors:
            raise ValueError("\n".join(errors))
        return warnings

    def validate_task_assignments(
        self, service_id: str, slots: dict, *, tasks: list[dict] | None = None,
        complete: bool = False, month: str | None = None, days: dict | None = None,
        connection=None, approved_slot_days: dict | None = None,
        acknowledged_warnings: list[str] | None = None, editor_override: bool = False,
        reuse_approved: bool = True, exception_snapshot: list[dict] | None = None,
    ) -> list[str]:
        warnings = self.task_assignment_warnings(
            service_id, slots, tasks=tasks, complete=complete, month=month,
            days=days, connection=connection, approved_slot_days=approved_slot_days,
            editor_override=editor_override, reuse_approved=reuse_approved, exception_snapshot=exception_snapshot,
        )
        if warnings and warnings != acknowledged_warnings:
            raise AssignmentWarnings(warnings)
        return warnings

    def replacement_aliases(self, service_id, people, *, connection=None) -> dict[str, str]:
        """Map alternate roster spellings to the one key kept for each Telegram account."""
        by_id = {p["telegram_id"]: p["key"] for p in people if p["telegram_id"]}
        keys = {p["key"] for p in people}
        with nullcontext(connection) if connection is not None else self._connection() as db:
            return {
                row["name"]: by_id[row["telegram_id"]]
                for row in db.execute(
                    "SELECT name, telegram_id FROM service_members WHERE service_id=?", (service_id,),
                )
                if row["name"] not in keys and row["telegram_id"] in by_id
            }

    def effective_assignments(self, service_id: str, event_date: str, *,
                              connection=None, keyed: bool = False, resolve_aliases: bool = True,
                              replacement_people: dict[str, dict] | None = None) -> dict[str, list[str]]:
        from .personal_delivery import current_roster_account
        from .schedule_plan import _apply_assignment_replacements, _approved_identities, plan_events

        target = date.fromisoformat(event_date)
        people = self.readiness_people(service_id, connection=connection)
        strict = keyed and not resolve_aliases
        by_key = {person["key"]: person for person in people} if strict else {}
        verified = set()
        result: dict[str, list[str]] = {}
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM schedule_plans WHERE service_id=? AND approved_json IS NOT NULL "
                "AND month BETWEEN ? AND ?",
                (service_id, (target - timedelta(days=7)).strftime("%Y-%m"),
                 (target + timedelta(days=7)).strftime("%Y-%m")),
            ).fetchall()
            replacements = self.list_replacements(
                service_id, event_date, connection=connection,
            )
            aliases = self.replacement_aliases(service_id, people, connection=connection) if keyed and resolve_aliases else {}
        for row in rows:
            plan = self._schedule_plan(row)
            if strict:
                verified.update(
                    (item["task"], current_roster_account(people, item["telegram_id"]))
                    for item in _approved_identities(plan, people)
                    if item["date"] == event_date and item["telegram_id"]
                )
            # Compute actual dates with the frozen keys, then normalize approved
            # slots before replay. A guest's display name must never be rekeyed.
            former = {
                (task, key): current
                for (_, task, key), current in self._former_roster_keys(
                    people, plan["approved"],
                    one_off=(item for item in plan["approved_one_off"] if item["date"] == event_date),
                    exceptions=(issue for issue in plan["approved_exceptions"] if issue["day"] == event_date),
                ).items()
            } if keyed else {}
            for event in plan_events(plan, people, keyed=keyed):
                if event.event_date == target:
                    for assignment in event.assignments:
                        names = result.setdefault(assignment.task, [])
                        name = former.get((assignment.task, assignment.name), assignment.name)
                        if strict and (person := by_key.get(name)) and person["telegram_id"]:
                            if assignment.name != person["name"]:
                                verified.add((assignment.task, person["telegram_id"]))
                        if name not in names:
                            names.append(name)
        effective = _apply_assignment_replacements(
            result, replacements, people, keyed=keyed,
            replacement_people=replacement_people, replacement_day=target,
        )
        if strict:
            # A contact may use a different roster name. Even a bare key
            # unique in the roster can describe two contacts on this task.
            verified.update(
                (r["task"], current_roster_account(people, r["telegram_id"]))
                for r in replacements if r["telegram_id"]
            )
            return {
                task: [key for key in keys if key in by_key and (task, by_key[key]["telegram_id"]) in verified]
                for task, keys in effective.items()
            }
        # Replay against the spelling saved in the approved plan. Only then
        # merge legacy keys, so a replacement of an alias still finds its slot.
        if aliases:
            # Explicit replacements were resolved by Telegram ID during replay.
            # An external volunteer's display name is not a roster alias.
            explicit = {(r["task"], r["new_name"]) for r in replacements if r["telegram_id"]}
            return {
                task: [key if (task, key) in explicit else aliases.get(key, key) for key in keys]
                for task, keys in effective.items()
            }
        return effective

    def replacement_old_keys(
        self, service_id, event_date, task, old_name, *, connection=None, people=None,
        assigned=None, displayed=None, allow_unscheduled=False,
        expected_id=NO_REPLACEMENT_PREVIEW,
    ) -> list[str]:
        """Resolve the outgoing assignment without guessing between namesakes."""
        if people is None:
            people = self.readiness_people(service_id, connection=connection)
        if assigned is None:
            assigned = self.effective_assignments(service_id, event_date, connection=connection, keyed=True)
        unscheduled = allow_unscheduled and not assigned
        if not unscheduled:
            if displayed is None:
                displayed = self.effective_assignments(service_id, event_date, connection=connection)
            if old_name not in displayed.get(task, ()):
                return []
        rows = self.list_replacements(service_id, event_date, connection=connection)
        if is_replaced(rows, task, old_name):
            return []
        saved_id = next((row["telegram_id"] for row in reversed(rows)
                         if row["task"] == task and row["new_name"] == old_name), None)
        current = assigned.get(task, ())
        candidates = [
            person for person in people
            if (task in person["tasks"] if unscheduled else person["key"] in current)
        ]
        keys = {p["key"] for p in candidates if p["name"] == old_name}
        if saved_id is not None:
            from .personal_delivery import current_roster_account

            saved_id = current_roster_account(people, saved_id)
            # A saved Telegram name need not coincide with any roster spelling.
            # Reject conflicting identities instead of silently choosing one.
            linked = {p["key"] for p in people if p["telegram_id"] == saved_id}
            if not linked:
                # External volunteers normally use their display name as a key.
                # Replay with distinct external keys to see whether a roster
                # namesake really holds a second slot under that same key.
                if any(p["key"] == old_name for p in candidates):
                    if unscheduled or old_name in self.effective_assignments(
                        service_id, event_date, connection=connection, keyed=True, replacement_people={},
                    ).get(task, ()):
                        return []
                linked.add(old_name)
            if keys - linked:
                return []
            keys = linked
        elif not keys:
            aliases = self.replacement_aliases(service_id, people, connection=connection)
            key = aliases.get(old_name, old_name)
            if unscheduled or key in current:
                keys.add(key)
        if expected_id is not NO_REPLACEMENT_PREVIEW and len(keys) == 1:
            account = saved_id or next((p["telegram_id"] for p in people if p["key"] in keys), None)
            if account != expected_id:
                return []
        return list(keys) if unscheduled else [key for key in current if key in keys]

    def _replacement_dependency_errors(
        self, service_id, day, tasks, people, before, after, changed_tasks, *, connection,
    ):
        """A replacement can retain an existing exception, never revive a resolved one."""
        rules = dependent_tasks(tasks)
        if not rules:
            return []
        approved, _ = self._approved_dependency_context(
            service_id, day[:7], people, connection=connection, effective=True,
        )
        retained = []

        def remember(issue):
            if issue not in approved:
                return False
            retained.append(issue)
            return True

        skills = {person["key"]: set(person["tasks"]) for person in people}
        _, previous = assignment_issues(
            tasks, {day: before}, skills, complete=False, accept_exception=remember,
        )
        errors, warnings = assignment_issues(
            tasks, {day: after}, skills, complete=False, accept_exception=retained.__contains__,
        )
        # A newly chosen duty holder needs approval even if the legacy
        # out-of-team warning text is unchanged.
        if rules.keys() & changed_tasks:
            previous = []
        return errors + [warning for warning in warnings if warning not in previous]

    def replacement_assignment_errors(
        self, service_id: str, event_date: str, task: str, old_name: str, new_name: str,
        *, connection=None, telegram_id: int | None = None,
    ) -> list[str]:
        if connection is None:
            with self._connection(notify=False) as db:
                db.execute("BEGIN")
                return self.replacement_assignment_errors(
                    service_id, event_date, task, old_name, new_name, connection=db, telegram_id=telegram_id,
                )
        tasks = self.assignment_tasks(service_id, event_date, connection=connection)
        people = self.readiness_people(service_id, connection=connection)
        # A poll answer may use another assignee's roster name as its
        # Telegram display name. Name-only schedules cannot represent both.
        namesakes = {
            person["key"] for person in people if telegram_id is not None
            and person["name"] == new_name and person["telegram_id"] != telegram_id
        }
        displayed = self.effective_assignments(service_id, event_date, connection=connection, keyed=False)
        if new_name in displayed.get(task, ()):
            # A previous replacement may already display this spelling for
            # another ID, even though its roster key has a different name.
            rows = self.list_replacements(service_id, event_date, connection=connection)
            existing = next((row for row in reversed(rows)
                             if row["task"] == task and row["new_name"] == new_name), None)
            if existing is not None and existing["telegram_id"] != telegram_id:
                return [_REPLACEMENT_NAME_CONFLICT]
        rules = dependent_tasks(tasks)
        if not rules and not namesakes:
            return []
        assigned = self.effective_assignments(
            service_id, event_date, connection=connection, keyed=True,
        )
        current = assigned.get(task, [])
        if namesakes.intersection(current):
            return [_REPLACEMENT_NAME_CONFLICT]
        if not rules:
            return []
        old_keys = self.replacement_old_keys(
            service_id, event_date, task, old_name, connection=connection,
            people=people, assigned=assigned, displayed=displayed,
        )
        if len(old_keys) != 1:
            return ["Назначение изменилось — откройте график заново."]
        candidates = [
            person["key"] for person in people
            if (person["telegram_id"] == telegram_id if telegram_id is not None
                else person["name"] == new_name and task in person["tasks"])
        ]
        if len(candidates) > 1:
            return ["Уточните Telegram-аккаунт заменяющего участника."]
        if telegram_id is not None and not candidates and any(
            person["name"] == new_name or person["key"] == new_name for person in people
        ):
            return [
                "Telegram-аккаунт заменяющего не совпадает с участником с таким именем. "
                "Подключите его аккаунт в составе служения и выберите замену заново."
            ]
        new_key = candidates[0] if candidates else new_name
        changed = {
            **assigned,
            task: [new_key if key == old_keys[0] else key for key in current],
        }
        return self._replacement_dependency_errors(
            service_id, event_date, tasks, people, assigned, changed, {task}, connection=connection,
        )

    def assignment_tasks(self, service_id: str, event_date: str, *,
                         connection=None) -> list[dict]:
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            row = connection.execute(
                "SELECT approved_tasks_json FROM schedule_plans WHERE service_id=? "
                "AND month=? AND approved_json IS NOT NULL",
                (service_id, event_date[:7]),
            ).fetchone()
            if row and row["approved_tasks_json"] is not None:
                return json.loads(row["approved_tasks_json"])
            return self.plan_tasks(service_id, connection=connection)

    def manual_replacement_tasks(self, service_id, event_date, *, connection=None):
        """Resolve missing modes for the interactive preview and its locked save."""
        if connection is None:
            with self._connection() as db:
                db.execute("BEGIN")
                return self.manual_replacement_tasks(service_id, event_date, connection=db)
        tasks = self.assignment_tasks(service_id, event_date, connection=connection)
        legacy = [t for t in tasks if t.get("requires_any") and not t.get("dependency_mode")]
        if legacy:
            current = {t["name"]: t for t in self.plan_tasks(service_id, connection=connection)}
            for task in legacy:
                rule = current.get(task["name"], {})
                if (rule.get("dependency_mode") == "preferred"
                        and set(rule.get("requires_any", ())) == set(task["requires_any"])
                        and all(anchor in current for anchor in task["requires_any"])):
                    task["dependency_mode"] = "preferred"
        return tasks

    def decline_scope_tasks(
        self, service_id: str, event_date: str, task: str, telegram_id: int,
        *, connection=None, name: str | None = None,
    ) -> list[str]:
        rules = dependent_tasks(self.assignment_tasks(service_id, event_date, connection=connection))
        if not rules:
            return [task]
        person = self.service_person(service_id, telegram_id, task)
        if person is None:
            return [task]
        assigned = self.effective_assignments(
            service_id, event_date, connection=connection, keyed=True,
        )
        keys = [
            item["key"] for item in self.readiness_people(service_id, connection=connection)
            if item["telegram_id"] == telegram_id
        ]
        if len(keys) != 1:
            return [task]
        own = [task_name for task_name, people in assigned.items() if keys[0] in people]
        if task not in own:
            return [task]
        return [task] + [
            duty for duty, anchors in rules.items()
            if task in anchors and duty in own
        ]

    def set_assignment_answer(
        self, service_id: str, event_date: str, task: str, telegram_id: int,
        status: str, *, name: str | None = None, expected_issue_id: int | None = None,
    ) -> list[tuple[str, str, bool]]:
        """A primary-role decline also declines its duty, in one transaction."""
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            answer_name, changed = self.set_confirmation(
                service_id, event_date, task, telegram_id, status,
                name=name, connection=connection, expected_issue_id=expected_issue_id,
            )
            tasks = self.decline_scope_tasks(
                service_id, event_date, task, telegram_id, connection=connection, name=answer_name,
            ) if status == "declined" else [task]
            if len(tasks) > 1 and any(
                duty in tasks[1:] and account == telegram_id
                for duty, _, account in self._conflicting_contacts(connection, service_id, event_date)
            ):
                raise PermissionError("Не удалось подтвердить владельца дополнительной обязанности.")
            return [(task, answer_name, changed)] + [
                (other, answer_name, self._save_confirmation(
                    connection, service_id, event_date, other, telegram_id,
                    answer_name, status,
                )) for other in tasks[1:]
            ]

    def _restore_office_task(self, connection) -> None:
        """Restore the editable task without losing implicit-task membership."""
        migration = "office-cleaning-explicit-task-v1"
        if connection.execute(
            "SELECT 1 FROM catalog_migrations WHERE name=?", (migration,),
        ).fetchone():
            return
        service_id = "office_cleaning"
        service = connection.execute(
            "SELECT name FROM services WHERE id=?", (service_id,),
        ).fetchone()
        if service is None:
            return
        tasks = connection.execute(
            "SELECT 1 FROM service_tasks WHERE service_id=?", (service_id,),
        ).fetchone()
        if tasks is None:
            name = service["name"]
            settings = connection.execute(
                "SELECT people_needed, people_max FROM readiness_settings WHERE service_id=?",
                (service_id,),
            ).fetchone() or {"people_needed": 1, "people_max": None}
            connection.execute(
                "INSERT INTO service_tasks "
                "(service_id, name, position, enabled, source, people_needed, people_max) "
                "VALUES (?, ?, 0, 1, 'admin', ?, ?)",
                (service_id, name, settings["people_needed"],
                 settings["people_max"] or settings["people_needed"]),
            )
            for member in connection.execute(
                "SELECT rowid, tasks_json FROM service_members WHERE service_id=?",
                (service_id,),
            ).fetchall():
                member_tasks = json.loads(member["tasks_json"])
                if name not in member_tasks:
                    member_tasks.append(name)
                    connection.execute(
                        "UPDATE service_members SET tasks_json=? WHERE rowid=?",
                        (json.dumps(member_tasks), member["rowid"]),
                    )
        self._restore_office_windows(connection)
        connection.execute(
            "INSERT INTO catalog_migrations (name) VALUES (?)", (migration,),
        )

    def _restore_office_sunday_windows(self, connection) -> None:
        """Repair Sunday windows skipped by the first explicit-task migration."""
        migration = "office-cleaning-sunday-window-v1"
        if connection.execute(
            "SELECT 1 FROM catalog_migrations WHERE name=?", (migration,),
        ).fetchone():
            return
        settings = connection.execute(
            "SELECT day_from FROM readiness_settings WHERE service_id=?",
            ("office_cleaning",),
        ).fetchone()
        if settings is not None and settings["day_from"] == 0:
            self._restore_office_windows(connection)
        connection.execute(
            "INSERT INTO catalog_migrations (name) VALUES (?)", (migration,),
        )

    def _restore_office_windows(self, connection) -> None:
        """Recover legacy implicit plans that froze only the window start."""
        from .schedule_plan import approved_fixed_days, approved_slot_days

        service_id = "office_cleaning"
        settings = self.get_readiness_settings(service_id, connection=connection)
        window = [settings["day_from"], settings["day_to"]]
        if window == [0, 0]:
            return
        plans = connection.execute(
            "SELECT * FROM schedule_plans WHERE service_id=? AND month>=?",
            (service_id, _current_month()),
        ).fetchall()
        for row in plans:
            plan = self._schedule_plan(row)
            values = {}
            for field in ("tasks", "approved_tasks"):
                # Older approvals without frozen offsets require manual review.
                if field == "approved_tasks" and (
                    plan["approved"] is None or row["approved_slot_days_json"] is None
                ):
                    continue
                tasks = plan.get(field)
                if (
                    not tasks or len(tasks) != 1 or not tasks[0].get("implicit")
                    or tasks[0].get("window") is not None
                    or tasks[0].get("day") is not None
                    or (tasks[0].get("default_day") or 0) != window[0]
                ):
                    continue
                updated = [{**tasks[0], "window": window, "implicit": False}]
                values[field + "_json"] = json.dumps(updated, ensure_ascii=False)
                plan[field] = updated
            if "approved_tasks_json" in values:
                published = {
                    **plan, "tasks": plan["approved_tasks"], "slots": plan["approved"],
                    "days": plan["approved_days"],
                }
                offsets = approved_slot_days(published, [])
                fixed = (
                    plan["approved_fixed_days"]
                    if row["approved_fixed_days_json"] is not None
                    else approved_fixed_days(published, [])
                )
                # Frozen dates take precedence over later membership changes.
                for day, tasks in plan["approved_slot_days"].items():
                    for task, assignments in tasks.items():
                        for key, offset in assignments.items():
                            offsets.setdefault(day, {}).setdefault(task, {})[key] = offset
                            if offset != window[0]:
                                fixed.setdefault(day, {}).setdefault(task, {}).setdefault(key, offset)
                values["approved_slot_days_json"] = json.dumps(offsets)
                values["approved_fixed_days_json"] = json.dumps(fixed)
            if values:
                if plan["approved"] is not None:
                    values["republish"] = 1
                values["updated_at"] = _utc_now()
                columns = ", ".join(field + "=?" for field in values)
                connection.execute(
                    f"UPDATE schedule_plans SET {columns} WHERE service_id=? AND month=?",
                    (*values.values(), service_id, plan["month"]),
                )

    def add_service_task(
        self, actor_id: int, service_id: str, name: str
    ) -> None:
        _validate_positive_id(actor_id, "actor_id")
        name = " ".join(name.split()) if isinstance(name, str) else ""
        if not name or len(name) > 60 or "\x00" in name:
            raise ValueError("Название задачи: от 1 до 60 символов.")
        with self._connection() as connection:
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            existing = connection.execute(
                "SELECT name, aliases_json, position FROM service_tasks "
                "WHERE service_id = ?",
                (service_id,),
            ).fetchall()
            key = normalized_name(name)
            for row in existing:
                if key in {
                    normalized_name(value)
                    for value in (row["name"], *json.loads(row["aliases_json"]))
                }:
                    raise ValueError(
                        f"Задача «{name}» уже есть: «{row['name']}»."
                    )
            connection.execute(
                "INSERT INTO service_tasks "
                "(service_id, name, position, enabled, source) "
                "VALUES (?, ?, ?, 1, 'admin')",
                (
                    service_id,
                    name,
                    max((row["position"] for row in existing), default=-1) + 1,
                ),
            )
            self._audit(
                connection, actor_id, "service_task_added", service_id,
                {"task": name},
            )

    def is_super_admin(self, telegram_id: int) -> bool:
        with self._connection() as connection:
            return connection.execute(
                "SELECT 1 FROM super_admins WHERE telegram_id = ?",
                (telegram_id,),
            ).fetchone() is not None

    def is_service_admin(self, telegram_id: int, service_id: str) -> bool:
        with self._connection() as connection:
            return connection.execute(
                "SELECT 1 FROM service_admins "
                "WHERE telegram_id = ? AND service_id = ?",
                (telegram_id, service_id),
            ).fetchone() is not None

    def add_service_admin(
        self,
        actor_id: int,
        service_id: str,
        telegram_id: int,
        username: str = "",
        display_name: str = "",
    ) -> None:
        _validate_positive_id(actor_id, "actor_id")
        _validate_positive_id(telegram_id, "telegram_id")
        normalized_username = username.strip()
        if normalized_username.startswith("@"):
            normalized_username = normalized_username[1:]
        if normalized_username and not re.fullmatch(
            r"[A-Za-z][A-Za-z0-9_]{4,31}", normalized_username
        ):
            raise ValueError("Некорректный Telegram username.")
        display_name = " ".join(display_name.split())
        if len(display_name) > 100 or "\x00" in display_name:
            raise ValueError("Имя администратора не должно превышать 100 символов.")
        with self._connection() as connection:
            self._require_super_admin(connection, actor_id)
            self._require_service(connection, service_id)
            existing = connection.execute(
                "SELECT 1 FROM service_admins "
                "WHERE service_id = ? AND telegram_id = ?",
                (service_id, telegram_id),
            ).fetchone()
            connection.execute(
                "INSERT INTO service_admins "
                "(service_id, telegram_id, username, display_name, created_by, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(service_id, telegram_id) DO UPDATE SET "
                "username = CASE WHEN excluded.username != '' "
                "THEN excluded.username ELSE service_admins.username END, "
                "display_name = CASE WHEN service_admins.display_name = '' "
                "THEN excluded.display_name ELSE service_admins.display_name END",
                (
                    service_id, telegram_id, normalized_username, display_name,
                    actor_id, _utc_now(),
                ),
            )
            if existing is None:
                self._audit(
                    connection, actor_id, "service_admin_added", service_id,
                    {"telegram_id": telegram_id},
                )

    def remove_service_admin(
        self,
        actor_id: int,
        service_id: str,
        telegram_id: int,
    ) -> None:
        _validate_positive_id(actor_id, "actor_id")
        _validate_positive_id(telegram_id, "telegram_id")
        with self._connection() as connection:
            self._require_super_admin(connection, actor_id)
            self._require_service(connection, service_id)
            cursor = connection.execute(
                "DELETE FROM service_admins "
                "WHERE service_id = ? AND telegram_id = ?",
                (service_id, telegram_id),
            )
            if cursor.rowcount:
                self._audit(
                    connection, actor_id, "service_admin_removed", service_id,
                    {"telegram_id": telegram_id},
                )

    def set_group_chat(
        self,
        actor_id: int,
        service_id: str,
        group_chat_id: int,
        *,
        enabled: bool,
    ) -> None:
        _validate_positive_id(actor_id, "actor_id")
        if group_chat_id == 0:
            raise ValueError("ID группового чата не может быть равен нулю")
        with self._connection() as connection:
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            is_super_admin = connection.execute(
                "SELECT 1 FROM super_admins WHERE telegram_id = ?",
                (actor_id,),
            ).fetchone() is not None
            if not is_super_admin:
                if not enabled:
                    raise PermissionError(
                        "Отключить служение может только суперадминистратор."
                    )
                # Админ служения — только группа и не чужая: иначе он слал
                # бы напоминания в чат другого служения или личный чат.
                if group_chat_id > 0:
                    raise ValueError(
                        "Укажите групповой чат (ID группы отрицательный)."
                    )
                current = connection.execute(
                    "SELECT group_chat_id FROM services WHERE id = ?",
                    (service_id,),
                ).fetchone()
                own_chat = current is not None and (
                    current["group_chat_id"] == group_chat_id
                )
                if not own_chat and connection.execute(
                    "SELECT 1 FROM services WHERE group_chat_id = ? "
                    "AND id != ?",
                    (group_chat_id, service_id),
                ).fetchone() is not None:
                    raise PermissionError(
                        "Этот чат уже привязан к другому служению — "
                        "общий чат для нескольких служений настраивает "
                        "супер-администратор."
                    )
            # Новый чат — тема прежнего чата к нему не относится.
            connection.execute(
                "UPDATE services SET group_thread_id = CASE "
                "WHEN group_chat_id IS ? THEN group_thread_id ELSE NULL END, "
                "group_chat_id = ?, enabled = ? WHERE id = ?",
                (group_chat_id, group_chat_id, int(enabled), service_id),
            )
            self._audit(
                connection, actor_id, "service_chat_updated", service_id,
                {"group_chat_id": group_chat_id, "enabled": enabled},
            )

    def issue_max_link_code(self, actor_id: int, service_id: str) -> str:
        code = secrets.token_urlsafe(12)
        digest = hashlib.sha256(code.encode()).hexdigest()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service(connection, service_id)
            self._require_service_editor(connection, actor_id, service_id)
            pending = connection.execute(
                "SELECT actor_id, candidate_id FROM max_link_codes WHERE service_id=? AND expires_at>? "
                "AND candidate_id IS NOT NULL", (service_id, datetime.now(timezone.utc).timestamp()),
            ).fetchone()
            if pending and not self._max_chat_in_use(connection, service_id, pending["candidate_id"]):
                try:
                    self._require_service_editor(connection, pending["actor_id"], service_id)
                except PermissionError:
                    pass  # Текущий администратор может заменить код бывшего администратора.
                else:
                    raise ValueError("Откройте настройки группового чата и подтвердите уже принятую замену.")
            connection.execute(
                "INSERT INTO max_link_codes (service_id, digest, actor_id, expires_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(service_id) DO UPDATE SET "
                "digest=excluded.digest, actor_id=excluded.actor_id, "
                "expires_at=excluded.expires_at, candidate_id=NULL, candidate_title=NULL",
                (service_id, digest, actor_id, int(datetime.now(timezone.utc).timestamp()) + 600),
            )
        return code

    def max_poll_marker(self, account_key: str) -> int | None:
        with self._connection(notify=False) as connection:
            row = connection.execute(
                "SELECT marker FROM max_poll_cursors WHERE account_key=?", (account_key,),
            ).fetchone()
            return row[0] if row else None

    def save_max_poll_marker(self, account_key: str, marker: int) -> None:
        with self._connection(notify=False) as connection:
            connection.execute(
                "INSERT INTO max_poll_cursors(account_key, marker) VALUES (?, ?) "
                "ON CONFLICT(account_key) DO UPDATE SET marker=excluded.marker",
                (account_key, marker),
            )

    def has_max_link_code(self, code: str) -> bool:
        with self._connection(notify=False) as connection:
            return connection.execute(
                "SELECT 1 FROM max_link_codes JOIN services ON id=service_id "
                "WHERE digest=? AND expires_at>? AND archived=0 AND candidate_id IS NULL",
                (hashlib.sha256(code.encode()).hexdigest(), datetime.now(timezone.utc).timestamp()),
            ).fetchone() is not None

    def redeem_max_link_code(self, code: str, chat_id: int, title: str) -> None:
        digest = hashlib.sha256(code.encode()).hexdigest()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT c.*, b.chat_id AS current_id FROM max_link_codes c "
                "JOIN services s ON s.id=c.service_id LEFT JOIN max_group_chats b "
                "ON b.service_id=c.service_id WHERE c.digest=? AND c.expires_at>? "
                "AND s.archived=0 AND c.candidate_id IS NULL",
                (digest, datetime.now(timezone.utc).timestamp()),
            ).fetchone()
            if row is None:
                return
            service_id = row["service_id"]
            try:
                self._require_service_editor(connection, row["actor_id"], service_id)
            except PermissionError:
                return
            owner = connection.execute(
                "SELECT service_id FROM max_group_chats WHERE chat_id=? AND service_id<>?",
                (chat_id, service_id),
            ).fetchone()
            if owner:
                self._queue_max_message(
                    connection, owner["service_id"], chat_id, "link:conflict:" + digest,
                    ["Этот MAX-чат уже назначен другому служению. "
                     "Отправьте команду в другом групповом чате."],
                )
                return
            if row["current_id"] is not None and row["current_id"] != chat_id:
                connection.execute(
                    "UPDATE max_link_codes SET candidate_id=?, candidate_title=? WHERE digest=?",
                    (chat_id, title, digest),
                )
            else:
                self._bind_max_chat(connection, row, chat_id, title, first_binding=row["current_id"] is None)

    def pending_max_link(self, actor_id: int, service_id: str) -> dict | None:
        with self._connection(notify=False) as connection:
            row = connection.execute(
                "SELECT candidate_title, digest FROM max_link_codes c WHERE service_id=? "
                "AND actor_id=? AND expires_at>? AND candidate_id IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM max_group_chats g "
                "WHERE g.chat_id=c.candidate_id AND g.service_id<>c.service_id)",
                (service_id, actor_id, datetime.now(timezone.utc).timestamp()),
            ).fetchone()
            return dict(row) if row else None

    def confirm_max_link(self, actor_id: int, service_id: str, token: str) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service(connection, service_id)
            self._require_service_editor(connection, actor_id, service_id)
            row = connection.execute(
                "SELECT * FROM max_link_codes WHERE service_id=? AND actor_id=? "
                "AND expires_at>? AND candidate_id IS NOT NULL",
                (service_id, actor_id, datetime.now(timezone.utc).timestamp()),
            ).fetchone()
            if row is None or row["digest"][:12] != token:
                raise ValueError("Запрос на замену устарел. Получите новый код.")
            if self._max_chat_in_use(connection, service_id, row["candidate_id"]):
                raise ValueError("Этот MAX-чат уже назначен другому служению.")
            self._bind_max_chat(connection, row, row["candidate_id"], row["candidate_title"])

    @staticmethod
    def _max_chat_in_use(connection, service_id: str, chat_id: int) -> bool:
        return connection.execute(
            "SELECT 1 FROM max_group_chats WHERE chat_id=? AND service_id<>?",
            (chat_id, service_id),
        ).fetchone() is not None

    def _bind_max_chat(self, connection, row, chat_id: int, title: str, *, first_binding=False) -> None:
        service_id = row["service_id"]
        # Первое подключение группы включает служение, как при назначении Telegram.
        connection.execute(
            "UPDATE services SET enabled=1 WHERE id=? AND group_chat_id IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM max_group_chats WHERE service_id=?)",
            (service_id, service_id),
        )
        binding = connection.execute(
            "SELECT chat_id FROM max_group_chats WHERE service_id=?", (service_id,),
        ).fetchone()
        if binding is not None and binding["chat_id"] != chat_id:
            previous_chat = binding["chat_id"]
            connection.execute(
                "INSERT OR REPLACE INTO max_schedule_failures (service_id, month, chat_id, telegram_signature) "
                "SELECT m.service_id, p.month, m.chat_id, m.telegram_signature FROM schedule_plans p "
                "JOIN max_messages m ON m.service_id=p.service_id AND m.chat_id=? "
                "AND m.event_key LIKE 'schedule:' || p.month || ':%' "
                "AND m.parts_json IS NOT NULL AND m.telegram_signature=p.telegram_publication_signature "
                "WHERE p.service_id=?",
                (previous_chat, service_id),
            )
            connection.execute(
                "DELETE FROM max_chat_schedule_history WHERE service_id=? AND chat_id=?",
                (service_id, previous_chat),
            )
            connection.execute(
                "INSERT INTO max_chat_schedule_history "
                "SELECT service_id, ?, month, signature, assignments_json "
                "FROM max_schedule_publications WHERE service_id=?",
                (previous_chat, service_id),
            )
            connection.execute("DELETE FROM max_schedule_publications WHERE service_id=?", (service_id,))
            connection.execute(
                "INSERT INTO max_schedule_publications "
                "SELECT service_id, month, signature, assignments_json "
                "FROM max_chat_schedule_history WHERE service_id=? AND chat_id=?",
                (service_id, chat_id),
            )
        connection.execute(
            "INSERT INTO max_group_chats VALUES (?, ?, ?) ON CONFLICT(service_id) "
            "DO UPDATE SET chat_id=excluded.chat_id, title=excluded.title",
            (service_id, chat_id, title),
        )
        connection.execute("DELETE FROM max_link_codes WHERE service_id=?", (service_id,))
        connection.execute(
            "UPDATE max_messages SET rejected=1 WHERE service_id=? AND chat_id<>? "
            "AND event_key LIKE 'schedule:%' AND (parts_json IS NOT NULL OR replacement_json IS NOT NULL)",
            (service_id, chat_id),
        )
        self._discard_superseded_max_images(connection, service_id)
        connection.execute(
            "UPDATE max_messages SET parts_json=NULL, replacement_json=NULL WHERE service_id=? AND chat_id<>? "
            "AND event_key NOT LIKE 'schedule:%' AND (parts_json IS NOT NULL OR replacement_json IS NOT NULL)",
            (service_id, chat_id),
        )
        connection.execute(
            "DELETE FROM max_group_reminder_parts WHERE chat_id<>? AND reminder_id IN "
            "(SELECT id FROM group_reminders WHERE service_id=?)", (chat_id, service_id),
        )
        if first_binding:
            connection.execute("SAVEPOINT max_link_history")
            try:
                self._snapshot_max_publications(connection, service_id)
            except Exception:
                connection.execute("ROLLBACK TO max_link_history")
                logging.getLogger(__name__).exception(
                    "Не удалось сохранить историю графиков при подключении MAX для %s", service_id,
                )
            finally:
                connection.execute("RELEASE max_link_history")
        name = connection.execute(
            "SELECT name FROM services WHERE id=?", (service_id,),
        ).fetchone()["name"].upper()
        self._queue_max_message(
            connection, service_id, chat_id, "link:" + row["digest"],
            [f"Чат назначен для служения «{name}». Сюда будут приходить "
             "уведомления о графике и напоминания о служении."],
        )
        self._audit(connection, row["actor_id"], "max_group_chat_updated", service_id,
                    {"chat_id": chat_id})

    def _snapshot_max_publications(self, connection, service_id: str) -> None:
        from .schedule_plan import max_schedule_version, visible_schedule

        # An Excel import can leave Telegram pointing at the preceding version.
        rows = connection.execute(
            "SELECT * FROM schedule_plans WHERE service_id=? "
            "AND approved_json IS NOT NULL AND message_id IS NOT NULL "
            "AND (source <> 'excel' OR publication_stale = 0)",
            (service_id,),
        ).fetchall()
        if not rows:
            return
        people = self.readiness_people(service_id, connection=connection)
        for row in rows:
            try:
                plan = visible_schedule(self, self._schedule_plan(row), connection=connection)
                signature, assignments = max_schedule_version(self, plan, people, connection=connection)
            except ValueError:
                logging.getLogger(__name__).exception(
                    "Пропущен исторический график MAX для %s на %s", service_id, row["month"],
                )
                continue
            connection.execute(
                "INSERT INTO max_schedule_publications (service_id, month, signature, assignments_json) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(service_id, month) DO NOTHING",
                (service_id, plan["month"], signature, json.dumps(assignments, ensure_ascii=False)),
            )

    @staticmethod
    def _queue_max_message(connection, service_id, chat_id, event_key, parts, *, replacement=None) -> int | None:
        cursor = connection.execute(
            "INSERT OR IGNORE INTO max_messages (service_id, chat_id, event_key, parts_json, replacement_json) "
            "SELECT ?, ?, ?, ?, ? FROM max_group_chats WHERE service_id=? AND chat_id=?",
            (service_id, chat_id, event_key, json.dumps(parts, ensure_ascii=False) if parts is not None else None,
             json.dumps(replacement, ensure_ascii=False) if replacement is not None else None, service_id, chat_id),
        )
        return cursor.lastrowid if cursor.rowcount else None

    def max_schedule_publication(self, service_id: str, month: str, *, connection=None) -> dict | None:
        with nullcontext(connection) if connection is not None else self._connection(notify=False) as connection:
            row = connection.execute(
                "SELECT p.signature, p.assignments_json, EXISTS (SELECT 1 FROM max_messages m "
                "JOIN max_group_chats c USING(service_id, chat_id) "
                "WHERE m.service_id=p.service_id AND m.event_key LIKE ?) AS queued "
                "FROM max_schedule_publications p WHERE p.service_id=? AND p.month=?",
                (f"schedule:{month}:%", service_id, month),
            ).fetchone()
            if row:
                return {
                    "signature": row["signature"],
                    "queued": bool(row["queued"]),
                    "assignments": json.loads(row["assignments_json"]),
                }
            return None

    def _record_max_schedule(
        self, connection, service_id, month, publication: MaxSchedulePublication | None,
    ) -> int | None:
        if publication is None:
            return
        chat_id = publication.chat_id
        signature = publication.signature
        note_days = json.dumps(publication.note_days) if publication.note_days is not None else None
        if signature == publication.previous_signature:
            if publication.replacement is None:
                # Явная повторная публикация возобновляет только последнюю версию.
                row = connection.execute(
                    "SELECT id, next_part, parts_json, replacement_json, rejected FROM max_messages "
                    "WHERE service_id=? AND chat_id=? AND event_key LIKE ? "
                    "AND EXISTS (SELECT 1 FROM max_group_chats c JOIN max_schedule_publications p USING(service_id) "
                    "WHERE c.service_id=? AND c.chat_id=? AND p.month=? AND p.signature=?) "
                    "ORDER BY id DESC LIMIT 1",
                    (service_id, chat_id, f"schedule:{month}:%", service_id, chat_id, month, signature),
                ).fetchone()
                pending = row and (row["parts_json"] is not None or row["replacement_json"] is not None)
                delivered = row and not pending and row["next_part"] > 0 and not row["rejected"]
                if pending or delivered:
                    connection.execute(
                        "UPDATE max_messages SET rejected=0, schedule_notes_stale=0, "
                        "schedule_note_days_json=COALESCE(?, schedule_note_days_json), schedule_approved_at="
                        "(SELECT approved_at FROM schedule_plans WHERE service_id=? AND month=?) WHERE id=?",
                        (note_days, service_id, month, row["id"]),
                    )
                if delivered:
                    # The exact same payload was delivered before reapproval.
                    connection.execute(
                        "UPDATE schedule_plans SET max_approved_at=approved_at WHERE service_id=? AND month=?",
                        (service_id, month),
                    )
            return
        cursor = connection.execute(
            "INSERT INTO max_schedule_publications (service_id, month, signature, assignments_json) "
            "SELECT ?, ?, ?, ? FROM max_group_chats WHERE service_id=? AND chat_id=? "
            "ON CONFLICT(service_id, month) DO UPDATE SET signature=excluded.signature, "
            "assignments_json=excluded.assignments_json WHERE signature<>excluded.signature",
            (service_id, month, signature, json.dumps(publication.assignments, ensure_ascii=False),
             service_id, chat_id),
        )
        current = self.max_schedule_publication(service_id, month, connection=connection)
        if cursor.rowcount or (
            publication.parts is not None and current is not None
            and current["signature"] == signature and not current["queued"]
        ):
            event_key = f"schedule:{month}:{secrets.token_hex(12)}"
            message_id = self._queue_max_message(
                connection, service_id, chat_id, event_key, publication.parts, replacement=publication.replacement,
            )
            if message_id is None:
                raise RuntimeError("Не удалось поставить график в очередь MAX.")
            connection.execute(
                "UPDATE max_messages SET schedule_note_days_json=?, "
                "schedule_approved_at=(SELECT approved_at FROM schedule_plans "
                "WHERE service_id=? AND month=?) WHERE id=?", (note_days, service_id, month, message_id),
            )
            self._discard_superseded_max_images(connection, service_id)
            if publication.image is not None:
                connection.execute(
                    "INSERT INTO max_publication_images(message_id, part, png) VALUES (?, ?, ?)",
                    (message_id, publication.image_part, publication.image),
                )
            return message_id
        return None

    def _try_record_max_schedule(
        self, connection, service_id, month, publication, *, preparation_failed_chat=None,
        telegram_signature=None,
    ) -> bool:
        if publication is None and preparation_failed_chat is None:
            return True
        chat_id = publication.chat_id if publication is not None else preparation_failed_chat
        saved = False
        if publication is not None:
            connection.execute("SAVEPOINT max_schedule_queue")
            try:
                signature, _, _ = self._max_replacement_snapshot(
                    connection, service_id, month, previous_signature=publication.signature,
                )
                binding = connection.execute(
                    "SELECT chat_id FROM max_group_chats WHERE service_id=?", (service_id,),
                ).fetchone()
                if signature == publication.signature.partition(":")[0] and binding and binding["chat_id"] == chat_id:
                    self._record_max_schedule(connection, service_id, month, publication)
                    if telegram_signature:
                        connection.execute(
                            "UPDATE max_messages SET telegram_signature=? WHERE id=(SELECT MAX(id) FROM max_messages "
                            "WHERE service_id=? AND chat_id=? AND event_key LIKE ?) AND parts_json IS NOT NULL",
                            (telegram_signature, service_id, chat_id, f"schedule:{month}:%"),
                        )
                    saved = True
                else:
                    logging.getLogger(__name__).info("Публикация MAX устарела для %s на %s", service_id, month)
            except Exception:
                connection.execute("ROLLBACK TO max_schedule_queue")
                logging.getLogger(__name__).exception(
                    "График %s на %s не поставлен в очередь MAX", service_id, month,
                )
            finally:
                connection.execute("RELEASE max_schedule_queue")
        if saved:
            connection.execute(
                "DELETE FROM max_schedule_failures WHERE service_id=? AND month=? "
                "AND (chat_id=? OR telegram_signature=?)",
                (service_id, month, chat_id, telegram_signature),
            )
        else:
            connection.execute(
                "INSERT INTO max_schedule_failures (service_id, month, chat_id, telegram_signature) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(service_id, month, chat_id) DO UPDATE "
                "SET telegram_signature=COALESCE(excluded.telegram_signature, telegram_signature)",
                (service_id, month, chat_id, telegram_signature),
            )
        return saved

    def queue_manual_max_reminder(
        self, service_id: str, chat_id: int, request_id: str, text: str, *,
        reminder_id: int | None = None, event_date: str | None = None, ttl_hours: int | None = None,
    ) -> bool:
        from . import reminder_journal
        from .max_api import reminder_message_parts
        from .ui import plain_text

        if not plain_text(text).strip():
            raise ValueError("После подстановки полей текст напоминания пуст.")
        if reminder_id is None:
            raise ValueError("Не удалось определить напоминание для MAX.")
        parts = reminder_message_parts(text)
        with self._connection(notify=False) as connection:
            message_id = self._queue_max_message(
                connection, service_id, chat_id, f"manual:{request_id}", parts,
            )
            if message_id is None:
                return False
            for index, part in enumerate(parts):
                delivery_id = reminder_journal.enqueue(
                    connection, service_id, reminder_id, event_date, "max", "manual", ttl_hours,
                    key=f"max:manual:{message_id}:{index}", request_id=request_id,
                )
                reminder_journal.set_body(connection, delivery_id, part)
            return True

    @staticmethod
    def _record_max_receipt(connection, key, chat_id, mid, sent_at) -> int | None:
        from . import reminder_journal

        row = connection.execute(
            "SELECT id FROM reminder_journal WHERE delivery_key=?", (key,),
        ).fetchone()
        # Manual items queued before this migration have no reminder metadata.
        if not row:
            return None
        # This is the first write in both advance methods. Even a full rollback
        # of the subsequent cursor update must leave proof of the accepted POST.
        connection.execute(
            "INSERT INTO max_pending_receipts(delivery_id,chat_id,message_id,sent_at) VALUES(?,?,?,?) "
            "ON CONFLICT(delivery_id) DO NOTHING",
            (row["id"], chat_id, mid, reminder_journal.stamp(sent_at)),
        )
        connection.commit()
        return row["id"]

    def _finish_max_receipt(self, delivery_id: int | None) -> None:
        """Append history only after committing the receipt and the queue cursor."""
        if delivery_id is None:
            return
        from . import reminder_journal

        try:
            with self._connection(notify=False) as connection:
                row = connection.execute(
                    "SELECT * FROM max_pending_receipts WHERE delivery_id=?", (delivery_id,),
                ).fetchone()
                if row:
                    reminder_journal._accept(
                        connection, delivery_id, row["chat_id"], row["message_id"],
                        datetime.fromisoformat(row["sent_at"]),
                    )
                    connection.execute("DELETE FROM max_pending_receipts WHERE delivery_id=?", (delivery_id,))
        except sqlite3.Error:
            logging.getLogger(__name__).warning("Повтор записи подтверждения MAX №%s отложен", delivery_id)
            return
        try:
            with self._connection(notify=False) as connection:
                reminder_journal._finish_receipt(connection, delivery_id)
        except sqlite3.Error:
            # The minute job reconciles receipt_pending without another POST.
            logging.getLogger(__name__).warning("Повтор записи истории MAX №%s отложен", delivery_id)

    def flush_max_receipts(self) -> None:
        """Retry bookkeeping for accepted posts without sending them again."""
        with self._connection(notify=False) as connection:
            rows = connection.execute("""
                SELECT r.*, m.id AS manual_id, m.next_part AS manual_index,
                       p.reminder_id, p.event_date, p.generation, p.next_part AS auto_index
                FROM max_pending_receipts r JOIN reminder_journal j ON j.id=r.delivery_id
                LEFT JOIN max_messages m ON m.id=CAST(substr(j.delivery_key,length('max:manual:')+1) AS INTEGER)
                    AND m.parts_json IS NOT NULL AND m.chat_id=r.chat_id
                    AND j.delivery_key='max:manual:' || m.id || ':' || m.next_part
                LEFT JOIN max_group_reminder_parts p ON p.reminder_id=j.reminder_id
                    AND p.event_date=j.event_date AND p.chat_id=r.chat_id
                    AND j.delivery_key='max:auto:' || p.generation || ':' || p.next_part
            """).fetchall()
        for row in rows:
            # Recover a rolled-back cursor after restart only when it still
            # points at this exact part of the original queue generation.
            receipt = row["message_id"], datetime.fromisoformat(row["sent_at"])
            if row["manual_id"] is not None:
                self.pending_manual_max_receipts[row["manual_id"]] = (row["manual_index"], *receipt)
            elif row["generation"] is not None:
                key = row["reminder_id"], row["event_date"], row["chat_id"]
                self.pending_group_max_receipts[key] = (row["generation"], row["auto_index"], *receipt)
            else:
                self._finish_max_receipt(row["delivery_id"])
        for message_id, (index, mid, sent_at) in list(self.pending_manual_max_receipts.items()):
            try:
                self.advance_max_message(message_id, index=index, mid=mid, sent_at=sent_at)
            except sqlite3.Error:
                logging.getLogger(__name__).warning("Сохранение позиции ручного сообщения MAX отложено")
        for key, (generation, index, mid, sent_at) in list(self.pending_group_max_receipts.items()):
            try:
                # The render may have changed since the POST. Keep the final
                # accepted cursor for fresh validation by the regular worker.
                self.advance_max_group_reminder(
                    *key, index, generation=generation, complete=False, mid=mid, sent_at=sent_at,
                )
            except sqlite3.Error:
                logging.getLogger(__name__).warning("Сохранение позиции планового сообщения MAX отложено")

    @staticmethod
    def _fail_max_parts(connection, key, reason, *, retry=False):
        from . import reminder_journal

        rows = connection.execute(
            "SELECT id FROM reminder_journal WHERE delivery_key GLOB ? "
            "AND status IN ('queued', 'send_retry') "
            "AND id NOT IN (SELECT delivery_id FROM max_pending_receipts)", (key,),
        ).fetchall()
        for row in rows:
            reminder_journal.failed(connection, row["id"], reason, retry=retry)

    def retry_manual_max_reminder(self, message_id: int, index: int, reason: str) -> None:
        with self._connection(notify=False) as connection:
            self._fail_max_parts(connection, f"max:manual:{message_id}:{index}", reason, retry=True)

    def close_obsolete_max_journal_entries(self, today: date | None = None) -> None:
        """Close obsolete jobs, including paused ones that cannot reach the retry worker."""
        from . import reminder_journal

        with self._connection(notify=False) as connection:
            if today is not None:
                # Active ranges are rechecked against the current approved schedule
                # by the retry worker. Its deadline may have been extended.
                connection.execute(
                    "DELETE FROM max_group_reminder_parts AS p "
                    "WHERE COALESCE(p.last_day,p.event_date) < ? AND ("
                    "p.ordinary_only=1 OR date(p.event_date,'+6 days') < ? OR p.run_date IS NULL "
                    "OR NOT EXISTS (SELECT 1 FROM group_reminders r JOIN services s ON s.id=r.service_id "
                    "JOIN max_group_chats c ON c.service_id=s.id AND c.chat_id=p.chat_id "
                    "WHERE r.id=p.reminder_id AND r.enabled=1 AND s.enabled=1 AND s.archived=0))",
                    (today.isoformat(), today.isoformat()),
                )
            rows = connection.execute(
                "SELECT j.id FROM reminder_journal j "
                "WHERE j.channel='max' AND j.status IN ('queued','send_retry') "
                "AND j.id NOT IN (SELECT delivery_id FROM max_pending_receipts) AND ("
                " (j.delivery_key GLOB 'max:auto:*' AND NOT EXISTS ("
                "   SELECT 1 FROM max_group_reminder_parts p "
                "   WHERE p.reminder_id=j.reminder_id AND p.event_date=j.event_date "
                "   AND j.delivery_key GLOB 'max:auto:' || p.generation || ':*')) "
                " OR (j.delivery_key GLOB 'max:manual:*' AND NOT EXISTS ("
                "   SELECT 1 FROM max_messages m "
                "   WHERE m.id=CAST(substr(j.delivery_key,length('max:manual:')+1) AS INTEGER) "
                "   AND m.parts_json IS NOT NULL AND m.rejected=0)))",
            ).fetchall()
            for row in rows:
                reminder_journal.failed(connection, row["id"], "queue_cancelled")

    def pending_max_messages(self, service_id=None, *, chat_id=None) -> list[dict]:
        with self._connection(notify=False) as connection:
            rows = connection.execute(
                "SELECT m.*, i.part AS image_part, i.token AS image_token FROM max_messages m "
                "LEFT JOIN max_publication_images i ON i.message_id=m.id "
                "JOIN max_group_chats c USING(service_id, chat_id) "
                "JOIN services s ON s.id=m.service_id "
                "WHERE m.rejected=0 AND (m.parts_json IS NOT NULL OR m.replacement_json IS NOT NULL) "
                "AND s.archived=0 AND (s.enabled=1 OR m.event_key LIKE 'link:%' OR m.event_key LIKE 'manual:%') "
                "AND (? IS NULL OR m.service_id=?) AND (? IS NULL OR m.chat_id=?) "
                "ORDER BY m.id",
                (service_id, service_id, chat_id, chat_id),
            ).fetchall()
            return [dict(row) for row in rows]

    def max_image_data(self, message_id: int) -> bytes | None:
        with self._connection(notify=False) as connection:
            row = connection.execute(
                "SELECT png FROM max_publication_images WHERE message_id=?", (message_id,),
            ).fetchone()
            return row[0] if row else None

    def save_max_image_token(self, message_id: int, token: str | None) -> None:
        with self._connection(notify=False) as connection:
            connection.execute(
                "UPDATE max_publication_images SET token=? WHERE message_id=?", (token, message_id),
            )

    def max_message_delivered(self, message_id: int) -> bool:
        with self._connection(notify=False) as connection:
            row = connection.execute(
                "SELECT next_part, parts_json, rejected FROM max_messages WHERE id=?",
                (message_id,),
            ).fetchone()
            return bool(row and row["next_part"] > 0 and row["parts_json"] is None and not row["rejected"])

    def set_max_message_parts(self, message_id: int, parts: list[str]) -> None:
        with self._connection() as connection:
            connection.execute(
                "UPDATE max_messages SET parts_json=?, replacement_json=NULL WHERE id=? AND replacement_json IS NOT NULL",
                (json.dumps(parts, ensure_ascii=False), message_id),
            )

    def max_message_pending(self, message_id: int, chat_id: int) -> bool:
        with self._connection(notify=False) as connection:
            return connection.execute(
                "SELECT 1 FROM max_messages m JOIN max_group_chats c USING(service_id, chat_id) "
                "JOIN services s ON s.id=m.service_id WHERE m.id=? AND m.chat_id=? "
                "AND m.rejected=0 AND (m.parts_json IS NOT NULL OR m.replacement_json IS NOT NULL) AND s.archived=0 "
                "AND (s.enabled=1 OR m.event_key LIKE 'link:%' OR m.event_key LIKE 'manual:%')",
                (message_id, chat_id),
            ).fetchone() is not None

    def advance_max_message(
        self, message_id: int, *, index: int | None = None, mid: str | None = None,
        sent_at: datetime | None = None,
    ) -> None:
        delivery_id = None
        with self._connection() as connection:
            row = connection.execute(
                "SELECT parts_json, next_part, chat_id FROM max_messages WHERE id=?",
                (message_id,),
            ).fetchone()
            if row and index is not None:
                delivery_id = self._record_max_receipt(
                    connection, f"max:manual:{message_id}:{index}", row["chat_id"], mid, sent_at,
                )
            if row and row["parts_json"] is not None and (index is None or row["next_part"] == index):
                next_part = row["next_part"] + 1
                connection.execute(
                    "DELETE FROM max_publication_images WHERE message_id=? AND part=?",
                    (message_id, row["next_part"]),
                )
                parts = json.loads(row["parts_json"])
                if index is not None and next_part < len(parts):
                    parts[:next_part] = [""] * next_part
                connection.execute(
                    "UPDATE max_messages SET next_part=?, parts_json=? WHERE id=?",
                    (next_part, json.dumps(parts, ensure_ascii=False) if next_part < len(parts)
                     else None, message_id),
                )
                if next_part == len(parts):
                    connection.execute(
                        "UPDATE schedule_plans SET max_approved_at=m.schedule_approved_at "
                        "FROM max_messages m JOIN max_group_chats c USING(service_id,chat_id) "
                        "WHERE m.id=? AND m.schedule_approved_at IS NOT NULL AND m.rejected=0 "
                        "AND schedule_plans.service_id=m.service_id "
                        "AND m.event_key LIKE 'schedule:' || schedule_plans.month || ':%' "
                        "AND (max_approved_at IS NULL OR max_approved_at<m.schedule_approved_at)",
                        (message_id,),
                    )
        if index is not None:
            self.pending_manual_max_receipts.pop(message_id, None)
        self._finish_max_receipt(delivery_id)

    def reject_max_message(self, message_id: int, *, reason: str = "max_rejected") -> None:
        """Pause delivery while keeping the acknowledged parts for an explicit retry."""
        with self._connection() as connection:
            connection.execute("UPDATE max_publication_images SET token=NULL WHERE message_id=?", (message_id,))
            connection.execute(
                "UPDATE max_messages SET rejected=1, "
                "parts_json=CASE WHEN event_key LIKE 'manual:%' THEN NULL ELSE parts_json END "
                "WHERE id=? AND parts_json IS NOT NULL", (message_id,),
            )
            self._fail_max_parts(connection, f"max:manual:{message_id}:*", reason)
            service = connection.execute(
                "SELECT service_id FROM max_messages WHERE id=?", (message_id,),
            ).fetchone()
            if service:
                self._discard_superseded_max_images(connection, service["service_id"])

    @staticmethod
    def _discard_superseded_max_images(connection, service_id):
        # Only the newest publication of each month can resume after rejection.
        connection.execute(
            "DELETE FROM max_publication_images WHERE message_id IN ("
            "SELECT m.id FROM max_publication_images i JOIN max_messages m ON m.id=i.message_id "
            "WHERE m.service_id=? AND m.rejected=1 AND EXISTS ("
            "SELECT 1 FROM max_messages newer WHERE newer.service_id=m.service_id "
            "AND newer.chat_id=m.chat_id AND newer.id>m.id "
            "AND substr(newer.event_key,1,length('schedule:YYYY-MM:'))="
            "substr(m.event_key,1,length('schedule:YYYY-MM:'))))",
            (service_id,),
        )

    def max_schedule_failed_after_telegram(self, service_id: str, month: str, signature: str) -> bool:
        with self._connection(notify=False) as connection:
            return connection.execute(
                "SELECT 1 FROM max_schedule_failures WHERE service_id=? AND month=? AND telegram_signature=?",
                (service_id, month, signature),
            ).fetchone() is not None

    def max_schedule_delivery_failed(self, service_id: str, month: str, chat_id: int) -> bool:
        with self._connection(notify=False) as connection:
            if connection.execute(
                "SELECT 1 FROM max_schedule_failures WHERE service_id=? AND month=? AND chat_id=?",
                (service_id, month, chat_id),
            ).fetchone():
                return True
            row = connection.execute(
                "SELECT parts_json, replacement_json, next_part FROM max_messages WHERE service_id=? AND chat_id=? "
                "AND event_key LIKE ? ORDER BY id DESC LIMIT 1",
                (service_id, chat_id, f"schedule:{month}:%"),
            ).fetchone()

        return bool(row and (
            row["parts_json"] is not None or row["replacement_json"] is not None or row["next_part"] == -1
        ))

    def set_group_thread(
        self,
        actor_id: int,
        service_id: str,
        group_chat_id: int,
        thread_id: int | None,
    ) -> None:
        """Тема чата служения для напоминаний (команда /here в теме).

        Задать может суперадмин или админ служения и только в чате,
        привязанном к служению; thread_id None — общая тема.
        """
        _validate_positive_id(actor_id, "actor_id")
        if thread_id is not None:
            _validate_positive_id(thread_id, "thread_id")
        with self._connection() as connection:
            self._require_service(connection, service_id)
            self._require_service_editor(connection, actor_id, service_id)
            current = connection.execute(
                "SELECT group_chat_id FROM services WHERE id = ?",
                (service_id,),
            ).fetchone()
            if current["group_chat_id"] != group_chat_id:
                raise ValueError(
                    "Этот чат не привязан к служению. Сначала выберите его "
                    "в карточке служения."
                )
            connection.execute(
                "UPDATE services SET group_thread_id = ? WHERE id = ?",
                (thread_id, service_id),
            )
            self._audit(
                connection, actor_id, "service_thread_updated", service_id,
                {"group_chat_id": group_chat_id, "thread_id": thread_id},
            )

    def reset_group_thread(self, service_id: str, thread_id: int, *, chat_id: int | None = None) -> None:
        """Системный сброс темы, которой больше нет в чате (тема удалена)."""
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service(connection, service_id)
            # The caller observed a deleted topic in this specific chat.
            row = connection.execute("SELECT group_chat_id, group_thread_id FROM services WHERE id=?",
                                     (service_id,)).fetchone()
            if row["group_thread_id"] != thread_id or (chat_id is not None and row["group_chat_id"] != chat_id):
                return
            connection.execute(
                "UPDATE services SET group_thread_id = NULL "
                "WHERE id = ? AND group_thread_id = ?",
                (service_id, thread_id),
            )
            for pending in connection.execute(
                "SELECT id, payload_json FROM pending_replacement_notices WHERE service_id=?", (service_id,),
            ).fetchall():
                notice = json.loads(pending["payload_json"])
                if notice.get("group") and notice.get("chat_id") == row["group_chat_id"] and notice.get("thread_id") == thread_id:
                    notice["thread_id"] = None
                    connection.execute("UPDATE pending_replacement_notices SET payload_json=? WHERE id=?",
                                       (json.dumps(notice, ensure_ascii=False), pending["id"]))

    def set_service_enabled(
        self, actor_id: int, service_id: str, enabled: bool
    ) -> None:
        _validate_positive_id(actor_id, "actor_id")
        if not isinstance(enabled, bool):
            raise ValueError("enabled должен быть логическим значением")
        with self._connection() as connection:
            self._require_service_editor(connection, actor_id, service_id)
            if not enabled:
                self._require_super_admin(connection, actor_id)
            self._require_service(connection, service_id)
            connection.execute(
                "UPDATE services SET enabled = ? WHERE id = ?",
                (int(enabled), service_id),
            )
            self._audit(
                connection,
                actor_id,
                "service_enabled_updated",
                service_id,
                {"enabled": enabled},
            )

    def list_group_reminders(self, service_id: str) -> list[dict]:
        with self._connection() as connection:
            self._require_service(connection, service_id)
            rows = connection.execute(
                f"SELECT {_GROUP_REMINDER_COLUMNS} "
                f"FROM {reminder_issues.source(connection)} "
                "WHERE g.service_id = ? "
                "ORDER BY g.reminder_days, g.reminder_time, g.id",
                (service_id,),
            ).fetchall()
        return [
            {**dict(row), "enabled": bool(row["enabled"])}
            for row in rows
        ]

    def list_legacy_group_reminders(self, service_id: str) -> list[dict]:
        """Deprecated fallback used only if the migrated table is empty."""
        with self._connection() as connection:
            self._require_service(connection, service_id)
            rows = connection.execute(
                "SELECT id, service_id, reminder_days, reminder_time "
                "FROM service_reminders WHERE service_id = ? "
                "ORDER BY reminder_days, reminder_time, id",
                (service_id,),
            ).fetchall()
        return [
            {
                **dict(row),
                "body": None,
                "enabled": True,
                "created_at": "",
                "legacy": True,
            }
            for row in rows
        ]

    def get_group_reminder(self, reminder_id: int) -> dict | None:
        _validate_positive_id(reminder_id, "reminder_id")
        with self._connection() as connection:
            row = connection.execute(
                f"SELECT {_GROUP_REMINDER_COLUMNS} "
                f"FROM {reminder_issues.source(connection)} WHERE g.id = ?",
                (reminder_id,),
            ).fetchone()
        return (
            {**dict(row), "enabled": bool(row["enabled"])}
            if row is not None
            else None
        )

    def get_legacy_group_reminder(self, reminder_id: int) -> dict | None:
        """Deprecated fallback lookup for legacy scheduler jobs."""
        _validate_positive_id(reminder_id, "reminder_id")
        with self._connection() as connection:
            row = connection.execute(
                "SELECT id, service_id, reminder_days, reminder_time "
                "FROM service_reminders WHERE id = ?",
                (reminder_id,),
            ).fetchone()
        return (
            {
                **dict(row),
                "body": None,
                "enabled": True,
                "created_at": "",
                "legacy": True,
            }
            if row is not None
            else None
        )

    def add_group_reminder(
        self,
        actor_id: int,
        service_id: str,
        days: int,
        time: str,
        body: str | None = None,
        *,
        allow_duplicate: bool = False,
        task: str | None = None, issue_id: int | None = None, connection=None,
    ) -> int:
        _validate_positive_id(actor_id, "actor_id")
        self._validate_group_reminder_values(days, time, body, task)
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            if not connection.in_transaction:
                connection.execute("BEGIN IMMEDIATE")
            self._require_service(connection, service_id)
            self._require_service_editor(connection, actor_id, service_id)
            self._require_reminder_task(connection, service_id, task, issue_id=issue_id)
            self._ensure_group_schedule_unique(
                connection, service_id, days, time, allow_duplicate, task=task
            )
            cursor = connection.execute(
                "INSERT INTO group_reminders "
                "(service_id, body, reminder_days, reminder_time, task) "
                "VALUES (?, ?, ?, ?, ?)",
                (service_id, body.strip() if body else None, days, time, task),
            )
            reminder_id = cursor.lastrowid
            self._audit(
                connection,
                actor_id,
                "group_reminder_added",
                service_id,
                {
                    "reminder_id": reminder_id,
                    "reminder_days": days,
                    "reminder_time": time,
                    "has_custom_body": body is not None,
                    "task": task,
                },
            )
        return reminder_id

    def set_group_reminder_default_ttl(
        self, actor_id: int, service_id: str, ttl_hours: int | None
    ) -> None:
        _validate_positive_id(actor_id, "actor_id")
        self._validate_group_reminder_ttl(ttl_hours)
        with self._connection() as connection:
            self._require_service(connection, service_id)
            self._require_service_editor(connection, actor_id, service_id)
            connection.execute(
                "UPDATE services SET group_reminder_ttl_hours = ? WHERE id = ?",
                (ttl_hours, service_id),
            )
            self._audit(
                connection,
                actor_id,
                "group_reminder_default_ttl_updated",
                service_id,
                {"ttl_hours": ttl_hours},
            )

    def set_group_reminder_ttl(
        self, actor_id: int, reminder_id: int, ttl_hours: int | None, *, connection=None) -> None:
        _validate_positive_id(actor_id, "actor_id")
        _validate_positive_id(reminder_id, "reminder_id")
        self._validate_group_reminder_ttl(ttl_hours)
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            row = connection.execute(
                "SELECT service_id FROM group_reminders WHERE id = ?",
                (reminder_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Групповое напоминание больше не существует.")
            self._require_service_editor(connection, actor_id, row["service_id"])
            connection.execute(
                "UPDATE group_reminders SET ttl_hours = ? WHERE id = ?",
                (ttl_hours, reminder_id),
            )
            self._audit(
                connection,
                actor_id,
                "group_reminder_ttl_updated",
                row["service_id"],
                {"reminder_id": reminder_id, "ttl_hours": ttl_hours},
            )

    def update_group_reminder(
        self,
        actor_id: int,
        reminder_id: int,
        days: int | None = None,
        time: str | None = None,
        body=_UNSET,
        enabled: bool | None = None,
        *,
        allow_duplicate: bool = False, connection=None) -> None:
        _validate_positive_id(actor_id, "actor_id")
        _validate_positive_id(reminder_id, "reminder_id")
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM group_reminders WHERE id = ?",
                (reminder_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Групповое напоминание больше не существует.")
            self._require_service_editor(
                connection, actor_id, row["service_id"]
            )
            new_days = row["reminder_days"] if days is None else days
            new_time = row["reminder_time"] if time is None else time
            new_body = row["body"] if body is _UNSET else body
            new_enabled = bool(row["enabled"]) if enabled is None else enabled
            # Поля текста проверяются, только когда текст меняют: старый
            # текст не должен мешать выключить или перенести напоминание.
            self._validate_group_reminder_values(
                new_days, new_time,
                new_body if body is not _UNSET else None, row["task"],
            )
            if not isinstance(new_enabled, bool):
                raise ValueError("enabled должен быть логическим значением")
            # При переносе слот проверяется целиком. Без переноса текст и
            # выключение не проверяются, а повторное включение запрещено,
            # только если в слоте уже есть включённое напоминание.
            slot_changed = (new_days, new_time) != (
                row["reminder_days"], row["reminder_time"]
            )
            if slot_changed:
                self._ensure_group_schedule_unique(
                    connection,
                    row["service_id"],
                    new_days,
                    new_time,
                    allow_duplicate,
                    excluding_id=reminder_id,
                    task=row["task"],
                    period=dict(row),
                )
            elif new_enabled and not row["enabled"]:
                self._ensure_group_schedule_unique(
                    connection,
                    row["service_id"],
                    new_days,
                    new_time,
                    allow_duplicate,
                    excluding_id=reminder_id,
                    enabled_only=True,
                    task=row["task"],
                    period=dict(row),
                )
            if slot_changed:
                # Новый срок или время — новая отправка: отметки доставки
                # на предстоящие даты сбрасываются, иначе напоминание,
                # уже ушедшее на это воскресенье, молча не сработает.
                # Только групповое сообщение: предупреждения админу о
                # графике не повторяются. День запаса — на часовой пояс.
                connection.execute(
                    "DELETE FROM group_reminder_deliveries "
                    "WHERE reminder_id = ? AND event_date >= ? "
                    "AND (recipient_key LIKE 'group:%' OR recipient_key LIKE 'max:%')",
                    (reminder_id, (date.today() - timedelta(days=1)).isoformat()),
                )
                connection.execute(
                    "DELETE FROM max_group_reminder_parts WHERE reminder_id=? AND event_date>=?",
                    (reminder_id, (date.today() - timedelta(days=1)).isoformat()),
                )
            connection.execute(
                "UPDATE group_reminders SET body = ?, reminder_days = ?, "
                "reminder_time = ?, enabled = ? WHERE id = ?",
                (
                    new_body.strip() if new_body else None,
                    new_days,
                    new_time,
                    int(new_enabled),
                    reminder_id,
                ),
            )
            self._audit(
                connection,
                actor_id,
                "group_reminder_updated",
                row["service_id"],
                {
                    "reminder_id": reminder_id,
                    "reminder_days": new_days,
                    "reminder_time": new_time,
                    "has_custom_body": new_body is not None,
                    "enabled": new_enabled,
                },
            )

    def delete_group_reminder(self, actor_id: int, reminder_id: int) -> None:
        _validate_positive_id(actor_id, "actor_id")
        _validate_positive_id(reminder_id, "reminder_id")
        with self._connection() as connection:
            row = connection.execute(
                "SELECT service_id FROM group_reminders WHERE id = ?",
                (reminder_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Групповое напоминание больше не существует.")
            self._require_service_editor(
                connection, actor_id, row["service_id"]
            )
            connection.execute(
                "DELETE FROM group_reminders WHERE id = ?", (reminder_id,)
            )
            self._audit(
                connection,
                actor_id,
                "group_reminder_deleted",
                row["service_id"],
                {"reminder_id": reminder_id},
            )

    def merge_group_reminder(
        self,
        actor_id: int,
        target_id: int,
        body=_UNSET,
        *,
        expected_slot: tuple[int, str],
        expected_ttl=_UNSET,
        expected_task=_UNSET,
        expected_issue_id: int | None = None,
        source_id: int | None = None,
        source_slot: tuple[int, str] | None = None,
    ) -> None:
        """Объединяет напоминания с одинаковым расписанием в target_id.

        body — итоговый текст target (по умолчанию не меняется); source_id —
        напоминание, которое удаляется в той же транзакции. expected_slot и
        source_slot — расписания, показанные пользователю: если их успели
        изменить, объединение отклоняется. Отметки доставки source
        переносятся на target, чтобы уже отправленное не ушло повторно.
        """
        _validate_positive_id(actor_id, "actor_id")
        _validate_positive_id(target_id, "target_id")
        if source_id is not None:
            _validate_positive_id(source_id, "source_id")
            if source_id == target_id:
                raise ValueError("Нельзя объединить напоминание с самим собой.")
            if source_slot is None:
                raise ValueError("Не указано расписание объединяемого напоминания.")
        stale = ValueError(
            "Напоминания изменились. Откройте список напоминаний заново."
        )
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            target = connection.execute(
                "SELECT * FROM group_reminders WHERE id = ?", (target_id,)
            ).fetchone()
            if target is None:
                raise ValueError("Групповое напоминание больше не существует.")
            self._require_service_editor(
                connection, actor_id, target["service_id"]
            )
            if (
                (target["reminder_days"], target["reminder_time"])
                != tuple(expected_slot)
                or not target["enabled"]
            ):
                raise stale
            if expected_task is not _UNSET and target["task"] != expected_task:
                raise stale
            if expected_issue_id is not None:
                self._require_reminder_task(connection, target["service_id"], target["task"],
                                            issue_id=expected_issue_id)
            if expected_ttl is not _UNSET:
                service = connection.execute(
                    "SELECT group_reminder_ttl_hours FROM services WHERE id = ?",
                    (target["service_id"],),
                ).fetchone()
                if service is None:
                    raise ValueError("Служение больше не существует.")
                current_ttl = (
                    target["ttl_hours"]
                    if target["ttl_hours"] is not None
                    else service["group_reminder_ttl_hours"]
                )
                if current_ttl != expected_ttl:
                    raise stale
            if source_id is not None:
                source = connection.execute(
                    "SELECT service_id, reminder_days, reminder_time, task, "
                    "active_from, active_until FROM group_reminders WHERE id = ?",
                    (source_id,),
                ).fetchone()
                if source is None or source["service_id"] != target["service_id"]:
                    raise ValueError(
                        "Объединяемое напоминание больше не существует."
                    )
                if (
                    (source["reminder_days"], source["reminder_time"])
                    != tuple(source_slot)
                    # Напоминания разных задач не объединяются.
                    or source["task"] != target["task"]
                ):
                    raise stale
                if (source["active_from"], source["active_until"]) != (
                    target["active_from"], target["active_until"]
                ):
                    raise ValueError(
                        "У напоминаний разные периоды — объединить их нельзя. "
                        "Сохраните отдельно или выровняйте период."
                    )
            new_body = target["body"] if body is _UNSET else body
            self._validate_group_reminder_values(
                target["reminder_days"], target["reminder_time"],
                new_body if body is not _UNSET else None, target["task"],
            )
            connection.execute(
                "UPDATE group_reminders SET body = ? WHERE id = ?",
                (new_body.strip() if new_body else None, target_id),
            )
            if source_id is not None:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO group_reminder_deliveries (
                        reminder_id, event_date, recipient_key, delivered_at
                    )
                    SELECT ?, event_date, recipient_key, delivered_at
                    FROM group_reminder_deliveries WHERE reminder_id = ?
                    """,
                    (target_id, source_id),
                )
                connection.execute(
                    "DELETE FROM group_reminders WHERE id = ?", (source_id,)
                )
            self._audit(
                connection,
                actor_id,
                "group_reminder_merged",
                target["service_id"],
                {
                    "reminder_id": target_id,
                    "merged_reminder_id": source_id,
                    "has_custom_body": new_body is not None,
                },
            )

    def resolve_group_text(self, reminder: dict, service: dict) -> str:
        if reminder.get("body") is not None:
            return reminder["body"]
        if reminder.get("task"):
            return DEFAULT_TASK_TEMPLATE
        return service.get("group_template") or DEFAULT_GROUP_TEMPLATE

    def set_admin_report_template(
        self, actor_id: int, service_id: str, template: str | None, *, connection=None
    ) -> None:
        """Шаблон отчёта админам служения; None — встроенный."""
        _validate_positive_id(actor_id, "actor_id")
        if template is not None:
            if not isinstance(template, str) or not template.strip():
                raise ValueError("Шаблон отчёта не может быть пустым")
            validate_notification_template(
                template, ADMIN_REPORT_FIELDS, "Шаблон отчёта админам"
            )
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            self._require_service(connection, service_id)
            self._require_service_editor(connection, actor_id, service_id)
            connection.execute(
                "UPDATE services SET admin_report_template = ? WHERE id = ?",
                (template.strip() if template else None, service_id),
            )
            self._audit(
                connection, actor_id, "admin_report_template_updated",
                service_id, {"has_custom_template": template is not None},
            )

    def task_picker_rows(self, service_id):
        """Keep the exact catalog generation in the open Telegram picker."""
        with self._connection() as db:
            if not db.in_transaction:
                db.execute("BEGIN")
            return self.list_service_tasks(
                service_id, connection=db, include_ids=registry_relations.ready(db),
            )

    def assignment_field_plan(self, service_id, month, token):
        """Resolve the approved task and its snapshot in the same read transaction."""
        from .assignment_fields import AssignmentFieldResolutionError

        with self._connection() as db:
            if not db.in_transaction:
                db.execute("BEGIN")
            plan = self.get_schedule_plan(service_id, month, connection=db)
            if plan is None or plan.get("approved") is None:
                return plan, None
            if member_key_migration.installed(db):
                if token.startswith("i"):
                    issue = int(token[1:], 16)
                else:
                    # A legacy token is a hash of the old label. Refuse collisions
                    # and multiple generations even if only one is active today.
                    ids = [row[0] for row in db.execute(
                        "SELECT issue_id,name FROM issues WHERE service_id=?", (service_id,),
                    ) if task_token(row[1]) == token]
                    issue = ids[0] if len(ids) == 1 else None
                matches = [] if issue is None or not 0 < issue < 2**63 else db.execute(
                    "SELECT DISTINCT a.task_name FROM plans p JOIN plan_heads h USING(plan_id) "
                    "JOIN assignments a ON a.version_id=h.version_id AND a.service_id=p.service_id "
                    "WHERE p.service_id=? AND p.month=? AND h.kind='approved' AND a.issue_id=?",
                    (service_id, month, issue),
                ).fetchall()
                if len(matches) == 1:
                    return plan, matches[0][0]
            else:
                names = {t["name"] for t in plan.get("approved_tasks") or []}
                names.update(name for slots in plan["approved"].values() for name in slots)
                matches = [name for name in names if task_token(name) == token]
                if len(matches) == 1:
                    return plan, matches[0]
            raise AssignmentFieldResolutionError(
                "Задача поля удалена, переименована или неоднозначна. Выберите поле заново."
            )

    def linked_task_by_token(
        self, service_id: str, telegram_id: int, token: str
    ) -> str | None:
        """Resolve a current issue by ID. Old label tokens must be uniquely attributable."""
        with self._connection() as db:
            if member_key_migration.installed(db):
                from .task_reuse import current_issue_sql
                query = (
                    "SELECT c.task,c.issue_id FROM responsible_contacts c "
                    "WHERE c.service_id=? AND c.telegram_id=? AND c.issue_id="
                    + current_issue_sql("c.service_id", "c.task")
                )
                if token.startswith("i"):
                    if not re.fullmatch(r"i[1-9a-f][0-9a-f]{0,15}", token):
                        return None
                    issue = int(token[1:], 16)
                    if issue >= 2**63:
                        return None
                    rows = db.execute(query + " AND c.issue_id=?", (service_id, telegram_id, issue)).fetchall()
                    return rows[0][0] if len(rows) == 1 else None
                # A legacy message contains no generation. Never transfer its
                # answer to a newly created issue of the same name.
                matches = [r for r in db.execute(
                    "SELECT name,issue_id FROM issues WHERE service_id=?", (service_id,),
                ) if task_token(r[0]) == token]
                if len(matches) != 1:
                    return None
                rows = db.execute(query + " AND c.issue_id=?", (service_id, telegram_id, matches[0][1])).fetchall()
                return rows[0][0] if len(rows) == 1 and rows[0][0] == matches[0][0] else None
            names = [name for name, in db.execute(
                "SELECT DISTINCT task FROM responsible_contacts WHERE service_id=? AND telegram_id=?",
                (service_id, telegram_id),
            ) if task_token(name) == token]
            return names[0] if len(names) == 1 else None

    def set_confirmation(
        self,
        service_id: str,
        event_date: str,
        task: str,
        telegram_id: int,
        status: str,
        name: str | None = None,
        *,
        connection=None,
        expected_issue_id: int | None = None,
    ) -> tuple[str, bool]:
        """Ответ человека на личное напоминание: (имя, ответ изменился).

        Ответить может только привязанный к задаче пользователь. name —
        имя в графике на эту дату (у заменяющего может отличаться от
        имени контакта); по умолчанию — имя контакта.
        """
        _validate_positive_id(telegram_id, "telegram_id")
        if status not in {"confirmed", "declined"}:
            raise ValueError("Некорректный ответ")
        date.fromisoformat(event_date)
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            if not connection.in_transaction:
                connection.execute("BEGIN IMMEDIATE")
            self._require_service(connection, service_id)
            issue_column = "issue_id" if member_key_migration.installed(connection) else "NULL"
            contact = connection.execute(
                f"SELECT name,{issue_column} AS issue_id FROM responsible_contacts "
                "WHERE service_id = ? AND task = ? AND telegram_id = ?",
                (service_id, task, telegram_id),
            ).fetchone()
            if contact is None or (expected_issue_id is not None and contact["issue_id"] != expected_issue_id):
                raise PermissionError("Вы не привязаны к этой задаче.")
            if not self._confirmed_contact_owner(
                connection, service_id, task, contact["name"], telegram_id, event_date,
            ):
                raise PermissionError("Не удалось подтвердить владельца назначения.")
            if name and name != contact["name"]:
                # The alias may have passed to another substitute between
                # loading the schedule and opening this write transaction.
                from .personal_delivery import substitute_name_among

                if not substitute_name_among(
                    self, service_id, event_date, task, [name], telegram_id, connection=connection,
                ):
                    raise PermissionError("Не удалось подтвердить владельца замены.")
            answer_name = name or contact["name"]
            changed = self._save_confirmation(
                connection, service_id, event_date, task, telegram_id, answer_name, status,
            )
        return answer_name, changed

    @staticmethod
    def _save_confirmation(
        connection, service_id: str, event_date: str, task: str,
        telegram_id: int, name: str, status: str,
    ) -> bool:
        from .task_reuse import stale_contact

        # A linked duty can reach this writer without going through set_confirmation.
        if stale_contact(connection, service_id, task, telegram_id):
            raise PermissionError("Задача изменилась. Проверьте привязку участника.")
        stamp = _utc_now()
        if connection.projected:
            from .personal_delivery import delivery_accounts
            chain = delivery_accounts(connection, telegram_id)
            if len(chain) > 1:
                latest = next((row for row in connection.execute(
                    "SELECT telegram_id, updated_at FROM service_confirmations "
                    "WHERE service_id=? AND event_date=? AND task=? ORDER BY updated_at DESC, rowid DESC",
                    (service_id, event_date, task),
                ) if row[0] in chain), None)
                if latest and stamp <= latest[1]:
                    stamp = (datetime.fromisoformat(latest[1]) + timedelta(microseconds=1)).isoformat()
        cursor = connection.execute(
            """
            INSERT INTO service_confirmations (rowid,
                service_id, event_date, task, telegram_id, name, status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(rowid)
            DO UPDATE SET status = excluded.status,
                          name = excluded.name,
                          updated_at = excluded.updated_at
            WHERE service_confirmations.status != excluded.status
            """,
            (
                delivery_key_migration.existing(connection, "service_confirmations", service_id, event_date, task, telegram_id),
                service_id, event_date, task, telegram_id, name, status, stamp),
        )
        if cursor.rowcount:
            return True
        # Back on a previous account, its saved answer can match this click
        # while a newer answer on an intervening account says the opposite.
        if connection.projected:
            latest = ServiceRegistry._confirmation_statuses(connection, service_id, event_date, event_date)
            if latest.get((event_date, task, telegram_id), status) != status:
                connection.execute(
                    "UPDATE service_confirmations SET name=?, updated_at=? "
                    "WHERE service_id=? AND event_date=? AND task=? AND telegram_id=?",
                    (name, stamp, service_id, event_date, task, telegram_id),
                )
                return True
        return False

    @staticmethod
    def _confirmation_issue_filter(connection):
        """Keep old answers in history without attributing them to a new task of the same name."""
        from .task_reuse import current_issue_sql

        if not getattr(connection, "projected", True) or not member_key_migration.installed(connection):
            return ""
        return " AND c.issue_id=" + current_issue_sql("c.service_id", "c.task")

    def get_confirmation(
        self, service_id: str, event_date: str, task: str, telegram_id: int
    ) -> str | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT status FROM service_confirmations c "
                "WHERE service_id = ? AND event_date = ? AND task = ? "
                "AND telegram_id = ?" + self._confirmation_issue_filter(connection),
                (service_id, event_date, task, telegram_id),
            ).fetchone()
        return row["status"] if row else None

    @staticmethod
    def _confirmation_statuses(connection, service_id, first, last):
        """Read the latest answer per participant without rewriting its original account."""
        from .personal_delivery import delivery_chains

        rows = connection.execute(
            "SELECT event_date, task, telegram_id, status FROM service_confirmations c "
            "WHERE service_id=? AND event_date BETWEEN ? AND ?"
            + ServiceRegistry._confirmation_issue_filter(connection)
            + " ORDER BY updated_at, rowid",
            (service_id, first, last),
        ).fetchall()
        if not rows:
            return {}
        current = {
            previous: account for account, chain in delivery_chains(connection).items()
            for previous in chain[1:]
        }
        return {
            (day, task, current.get(telegram, telegram)): status
            for day, task, telegram, status in rows
        }

    def list_confirmations(
        self, service_id: str, event_date: str
    ) -> dict[tuple[str, str], str]:
        """{(задача, Telegram ID): status} на дату события."""
        with self._connection() as connection:
            connection.execute("BEGIN")
            statuses = self._confirmation_statuses(connection, service_id, event_date, event_date)
        return {(task, telegram): status for (_, task, telegram), status in statuses.items()}

    def save_admin_report(
        self,
        service_id: str,
        event_date: str,
        admin_id: int,
        message_id: int,
        assignments: dict,
        *,
        source_sunday: str | None = None,
        shared_ordinary: bool = False,
        approved_ordinary: bool = False,
    ) -> None:
        if source_sunday is not None:
            source_sunday = self._event_note_sunday(source_sunday)
        with self._connection() as connection:
            # A partial delivery leaves different snapshots per recipient.
            # Keep their update order even on a clock tie or a backward step.
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT MAX(updated_at) FROM admin_report_messages "
                "WHERE service_id=? AND event_date=?", (service_id, event_date),
            ).fetchone()[0]
            updated_at = _utc_now()
            if previous and updated_at <= previous:
                updated_at = (datetime.fromisoformat(previous) + timedelta(microseconds=1)).isoformat()
            connection.execute(
                """
                INSERT INTO admin_report_messages (
                    service_id, event_date, admin_id, message_id,
                    assignments_json, source_sunday, shared_ordinary, approved_ordinary, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(service_id, event_date, admin_id) DO UPDATE SET
                    message_id = excluded.message_id,
                    assignments_json = excluded.assignments_json,
                    source_sunday = excluded.source_sunday,
                    shared_ordinary = excluded.shared_ordinary,
                    approved_ordinary = excluded.approved_ordinary,
                    updated_at = excluded.updated_at
                """,
                (
                    service_id, event_date, admin_id, message_id,
                    json.dumps(assignments, ensure_ascii=False, sort_keys=True),
                    source_sunday,
                    int(shared_ordinary),
                    int(approved_ordinary),
                    updated_at,
                ),
            )

    def delete_admin_report(
        self, service_id: str, event_date: str, admin_id: int
    ) -> None:
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM admin_report_messages WHERE service_id = ? "
                "AND event_date = ? AND admin_id = ?",
                (service_id, event_date, admin_id),
            )

    def list_admin_reports(
        self, service_id: str, event_date: str, *, include_updated_at: bool = False,
        include_provenance: bool = False,
    ) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT admin_id, message_id, assignments_json, source_sunday, shared_ordinary, "
                "approved_ordinary, updated_at "
                "FROM admin_report_messages "
                "WHERE service_id = ? AND event_date = ? ORDER BY admin_id",
                (service_id, event_date),
            ).fetchall()
        return [
            {
                "admin_id": row["admin_id"],
                "message_id": row["message_id"],
                "assignments": json.loads(row["assignments_json"]),
                **({"updated_at": row["updated_at"]} if include_updated_at else {}),
                **({"approved_ordinary": bool(row["approved_ordinary"])} if include_provenance else {}),
                **({"source_sunday": row["source_sunday"]}
                   if row["source_sunday"] is not None else {}),
                **({"shared_ordinary": True} if row["shared_ordinary"] else {}),
            }
            for row in rows
        ]

    # --- Замена ответственного (этап 3.3) ---

    @staticmethod
    def _poll_row(row) -> dict | None:
        return dict(row) if row is not None else None

    def create_replacement_poll(
        self,
        poll_id: str,
        service_id: str,
        event_date: str,
        task: str,
        old_name: str,
        old_telegram_id: int | None,
        chat_id: int,
        message_id: int,
        notice_message_id: int | None,
        deadline: str,
        status: str = "open",
        started_at: str | None = None,
    ) -> None:
        """status="closed" — запрос без опроса (нет чата служения или опрос
        не отправился): ждёт /change."""
        date.fromisoformat(event_date)
        datetime.fromisoformat(deadline)
        if started_at is not None:
            datetime.fromisoformat(started_at)
        if status not in {"open", "closed"}:
            raise ValueError("Некорректное состояние опроса")
        with self._connection() as connection:
            self._require_service(connection, service_id)
            connection.execute(
                """
                INSERT INTO replacement_polls (
                    poll_id, service_id, event_date, task, old_name,
                    old_telegram_id, chat_id, message_id, notice_message_id,
                    deadline, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    poll_id, service_id, event_date, task, old_name,
                    old_telegram_id, chat_id, message_id, notice_message_id,
                    deadline, status, started_at or _utc_now(),
                ),
            )

    def get_replacement_poll(self, poll_id: str) -> dict | None:
        with self._connection() as connection:
            return self._poll_row(connection.execute(
                "SELECT * FROM replacement_polls WHERE poll_id = ?",
                (poll_id,),
            ).fetchone())

    def _current_poll_task_sql(self, connection) -> str:
        # A closed poll can still accept /change. Its old task must never
        # claim a newer task's request, including in an atomic exchange.
        if not self._has_identity_projection(connection):
            return "1"
        from .task_reuse import current_issue_sql

        current = current_issue_sql("p.service_id", "replacement_polls.task")
        return f"""EXISTS (
            SELECT 1 FROM identity_polls p
            WHERE p.service_id=replacement_polls.service_id AND p.kind='replacement'
            AND p.source_id=replacement_polls.poll_id AND p.issue_id={current}
        )"""

    def find_active_replacement_request(
        self, service_id: str, event_date: str, task: str, old_name: str, *, poll_id: str | None = None,
    ) -> dict | None:
        """Невыполненный запрос замены: идёт опрос или ждёт /change."""
        with self._connection() as connection:
            return self._poll_row(connection.execute(
                "SELECT * FROM replacement_polls WHERE service_id = ? "
                "AND event_date = ? AND task = ? AND old_name = ? "
                "AND filled = 0 AND (? IS NULL OR poll_id=?) "
                f"AND {self._current_poll_task_sql(connection)}",
                (service_id, event_date, task, old_name, poll_id, poll_id),
            ).fetchone())

    def replacement_poll_by_message(
        self, chat_id: int, message_id: int
    ) -> dict | None:
        """Опрос по сообщению опроса или по объявлению перед ним."""
        with self._connection() as connection:
            return self._poll_row(connection.execute(
                f"SELECT *, {self._current_poll_task_sql(connection)} AS current_task "
                "FROM replacement_polls WHERE chat_id = ? "
                "AND (message_id = ? OR notice_message_id = ?) "
                "ORDER BY created_at DESC LIMIT 1",
                (chat_id, message_id, message_id),
            ).fetchone())

    def list_unfilled_replacement_requests(self, since: str) -> list[dict]:
        """Запросы без назначенной замены на даты с since — для /change."""
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM replacement_polls WHERE filled = 0 "
                f"AND event_date >= ? AND {self._current_poll_task_sql(connection)} "
                "ORDER BY event_date, created_at",
                (since,),
            ).fetchall()
        return [dict(row) for row in rows]

    def claim_replacement_request(self, poll_id: str, *, notices=()) -> bool:
        """Отмечает запрос выполненным; False — замену уже назначили."""
        with self._connection(notify=False) as connection:
            self._retain_replacement_poll_stop(connection, poll_id)
            cursor = connection.execute(
                "UPDATE replacement_polls SET filled = 1, status = 'closed' "
                "WHERE poll_id = ? AND filled = 0",
                (poll_id,),
            )
            if cursor.rowcount:
                self._record_replacement_notices(connection, notices)
        return cursor.rowcount > 0

    @staticmethod
    def _record_replacement_notices(connection, notices, *, replacement=None):
        connection.executemany(
            "INSERT INTO pending_replacement_notices (id, service_id, payload_json, created_at) VALUES (?, ?, ?, ?)",
            [(notice["id"], notice["service_id"],
              json.dumps({**notice, "replacement": replacement}, ensure_ascii=False), _utc_now())
             for notice in notices],
        )

    @staticmethod
    def _expire_substitute_notices(connection, owner):
        # A returning account can later switch back to another former ID.
        # Retire pending personal sends at the transaction boundary, even if
        # exclusion and return occurred in the same second. Keep shared IDs out.
        connection.execute(
            "DELETE FROM pending_replacement_notices "
            "WHERE json_extract(payload_json,'$.recipient_role')='substitute' "
            "AND CAST(json_extract(payload_json,'$.chat_id') AS TEXT) IN ("
            "SELECT external_id FROM user_accounts WHERE provider='telegram' "
            "GROUP BY external_id HAVING MIN(user_id)=? AND MAX(user_id)=?)",
            (owner, owner),
        )

    def replacement_notice_current(self, notice: dict) -> bool:
        expected = notice.get("replacement")
        if expected is None:
            return True  # A stale-request notice describes the closed request.
        service_id = notice["service_id"]
        with self._connection(notify=False) as connection:
            row = connection.execute(
                "SELECT created_at FROM service_replacements "
                "WHERE service_id=? AND event_date=? AND task=? AND old_name=?",
                (service_id, expected["event_date"], expected["task"], expected["old_name"]),
            ).fetchone()
            if row is None or row["created_at"] != expected["created_at"]:
                return False
            active = self.list_replacements(service_id, expected["event_date"], connection=connection,
                                            source_sunday=expected["source_sunday"])
        return (any(all(row[key] == expected[key] for key in ("task", "old_name", "new_name", "telegram_id"))
                    for row in active)
                and not is_replaced(active, expected["task"], expected["new_name"]))

    def pending_replacement_notices(self, *, ids=None, due_only=False) -> list[dict]:
        with self._connection(notify=False) as connection:
            if ids is not None:
                if not ids:
                    return []
                rows = connection.execute(
                    "SELECT payload_json FROM pending_replacement_notices WHERE id IN ("
                    + ",".join("?" for _ in ids) + ") "
                    + ("AND retry_after <= ? " if due_only else "")
                    + "ORDER BY created_at, rowid", tuple(ids) + ((_utc_now(),) if due_only else ()),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT payload_json FROM pending_replacement_notices "
                    + ("WHERE retry_after <= ? " if due_only else "")
                    + "ORDER BY created_at, rowid LIMIT 100",
                    (_utc_now(),) if due_only else (),
                ).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def complete_replacement_notice(self, notice_id: str) -> None:
        with self._connection(notify=False) as connection:
            connection.execute("DELETE FROM pending_replacement_notices WHERE id=?", (notice_id,))

    def defer_replacement_notice(self, notice_id: str) -> None:
        with self._connection(notify=False) as connection:
            connection.execute("UPDATE pending_replacement_notices SET retry_after=? WHERE id=?",
                               ((datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(), notice_id))

    def release_replacement_request(self, poll_id: str) -> None:
        """Назначение не удалось — запрос снова ждёт /change."""
        with self._connection(notify=False) as connection:
            connection.execute(
                "UPDATE replacement_polls SET filled = 0 WHERE poll_id = ?",
                (poll_id,),
            )

    def list_open_replacement_polls(self) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM replacement_polls WHERE status = 'open' "
                "ORDER BY deadline, poll_id"
            ).fetchall()
        return [dict(row) for row in rows]

    def close_replacement_poll(self, poll_id: str) -> bool:
        """True — опрос закрыт этим вызовом (защита от двойного итога)."""
        with self._connection() as connection:
            self._retain_replacement_poll_stop(connection, poll_id)
            cursor = connection.execute(
                "UPDATE replacement_polls SET status = 'closed' "
                "WHERE poll_id = ? AND status = 'open'",
                (poll_id,),
            )
        return cursor.rowcount > 0

    @staticmethod
    def _retain_replacement_poll_stop(connection, poll_id):
        # Called before the open -> closed transition in the same transaction.
        # A later claim must not recreate an already acknowledged stop.
        connection.execute(
            "INSERT OR IGNORE INTO pending_replacement_poll_stops (poll_id, chat_id, message_id) "
            "SELECT poll_id, chat_id, message_id FROM replacement_polls "
            "WHERE poll_id=? AND status='open' AND filled=0 "
            "AND message_id > 0 AND chat_id <> 0", (poll_id,),
        )

    def pending_replacement_poll_stops(self, *, poll_id=None, due_only=False):
        clauses, params = [], []
        if poll_id is not None:
            clauses.append("poll_id=?"); params.append(poll_id)
        if due_only:
            clauses.append("retry_after<=?"); params.append(_utc_now())
        with self._connection(notify=False) as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM pending_replacement_poll_stops "
                + ("WHERE " + " AND ".join(clauses) if clauses else "")
                + " ORDER BY retry_after, rowid LIMIT 100", params,
            )]

    def complete_replacement_poll_stop(self, poll_id):
        with self._connection(notify=False) as connection:
            connection.execute("DELETE FROM pending_replacement_poll_stops WHERE poll_id=?", (poll_id,))

    def defer_replacement_poll_stop(self, poll_id):
        with self._connection(notify=False) as connection:
            connection.execute("UPDATE pending_replacement_poll_stops SET retry_after=? WHERE poll_id=?",
                               ((datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(), poll_id))

    def record_poll_answer(
        self,
        poll_id: str,
        telegram_id: int,
        username: str,
        full_name: str,
        can: bool | None,
    ) -> bool:
        """Ответ в опросе; can=None — голос отозван. False — опрос закрыт."""
        _validate_positive_id(telegram_id, "telegram_id")
        with self._connection(notify=False, actor=telegram_id, origin="replacement_vote") as connection:
            poll = connection.execute(
                "SELECT status FROM replacement_polls WHERE poll_id = ?",
                (poll_id,),
            ).fetchone()
            if poll is None or poll["status"] != "open":
                return False
            if can is None:
                connection.execute(
                    "DELETE FROM replacement_poll_answers "
                    "WHERE poll_id = ? AND telegram_id = ?",
                    (poll_id, telegram_id),
                )
                return True
            connection.execute(
                """
                INSERT INTO replacement_poll_answers (
                    poll_id, telegram_id, username, full_name, can,
                    answered_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(poll_id, telegram_id) DO UPDATE SET
                    username = excluded.username,
                    full_name = excluded.full_name,
                    can = excluded.can,
                    answered_at = excluded.answered_at
                """,
                (
                    poll_id, telegram_id, (username or "").lstrip("@"),
                    full_name or "", int(bool(can)), _utc_now(),
                ),
            )
        return True

    def list_poll_answers(self, poll_id: str) -> list[dict]:
        """Ответы в порядке времени: первый «Могу» — первый в списке."""
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT telegram_id, username, full_name, can, answered_at "
                "FROM replacement_poll_answers WHERE poll_id = ? "
                "ORDER BY answered_at, rowid",
                (poll_id,),
            ).fetchall()
        return [
            {**dict(row), "can": bool(row["can"])} for row in rows
        ]

    def task_member_ids(self, service_id: str, task: str) -> set[int]:
        """Telegram ID людей с этой задачей: «Списки» и привязки задачи."""
        with self._connection() as connection:
            members = connection.execute(
                "SELECT telegram_id, tasks_json FROM service_members "
                "WHERE service_id = ? AND telegram_id IS NOT NULL",
                (service_id,),
            ).fetchall()
            contacts = connection.execute(
                "SELECT telegram_id FROM responsible_contacts "
                "WHERE service_id = ? AND task = ?",
                (service_id, task),
            ).fetchall()
        ids = {
            row["telegram_id"] for row in members
            if task in json.loads(row["tasks_json"])
        }
        ids.update(row["telegram_id"] for row in contacts)
        return ids

    def service_person(
        self, service_id: str, telegram_id: int, task: str | None = None
    ) -> dict | None:
        """Человек служения по Telegram ID: имя привязки к задаче, иначе из
        состава, иначе из любой привязки."""
        with self._connection() as connection:
            row = (task is not None and connection.execute(
                "SELECT name, telegram_id, username FROM responsible_contacts "
                "WHERE service_id = ? AND task = ? AND telegram_id = ?",
                (service_id, task, telegram_id),
            ).fetchone()) or connection.execute(
                "SELECT name, telegram_id, username FROM service_members "
                "WHERE service_id = ? AND telegram_id = ? "
                "ORDER BY in_list DESC, rowid LIMIT 1",
                (service_id, telegram_id),
            ).fetchone() or connection.execute(
                "SELECT name, telegram_id, username FROM responsible_contacts "
                "WHERE service_id = ? AND telegram_id = ? "
                "ORDER BY updated_at DESC LIMIT 1",
                (service_id, telegram_id),
            ).fetchone()
        return dict(row) if row else None

    def note_seen_username(self, telegram_id: int, username: str) -> None:
        """Бот видел @username у этого Telegram ID (сам пользователь, не
        правка админа). Прежний username этого ID забывается. Без username
        сохраняется отметка «~ID» (такого username не бывает): старые ответы
        на опрос этого ID с прежним username больше не в счёт."""
        _validate_positive_id(telegram_id, "telegram_id")
        with self._connection(notify=False) as connection:
            self._observe_username(connection, telegram_id, username)

    @staticmethod
    def _observe_username(connection, telegram_id: int, username: str) -> None:
        """A username is mutable metadata, never evidence for changing an account."""
        value = (username or "").strip().lstrip("@")
        key = value.casefold() or f"~{telegram_id}"
        connection.execute(
            "DELETE FROM seen_usernames WHERE telegram_id=? AND username!=?", (telegram_id, key),
        )
        connection.execute(
            "INSERT INTO seen_usernames (username,telegram_id,seen_at) VALUES (?,?,?) "
            "ON CONFLICT(username) DO UPDATE SET telegram_id=excluded.telegram_id,seen_at=excluded.seen_at",
            (key, telegram_id, _utc_now()),
        )
        for table in ("service_members", "responsible_contacts"):
            connection.execute(
                f"UPDATE {table} SET username=? WHERE telegram_id=? AND username IS NOT ?",
                (value, telegram_id, value),
            )
            if value:
                connection.execute(
                    f"UPDATE {table} SET username='' WHERE telegram_id IS NOT ? AND lower(username)=?",
                    (telegram_id, key),
                )

    @staticmethod
    def _check_initial_binding(connection, service, name, account):
        if connection.execute(
            "SELECT 1 FROM service_members WHERE service_id=? AND name=? "
            "AND telegram_id IS NOT NULL AND telegram_id IS NOT ? "
            "UNION ALL SELECT 1 FROM responsible_contacts WHERE service_id=? AND name=? AND telegram_id IS NOT ?",
            (service, name, account, service, name, account),
        ).fetchone():
            raise ValueError("Аккаунт уже привязан. Смените его в веб-карточке «Команда».")

    @staticmethod
    def _open_telegram_account(connection, user, telegram, previous=None):
        # Match the catalog's timestamp format so that an exclusion can close
        # this account even in the same second. The intervals share one boundary.
        boundary = connection.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
        if previous is not None:
            connection.execute("UPDATE user_accounts SET valid_to=? WHERE account_id=? AND user_id=?",
                               (boundary, previous, user))
        else:
            connection.execute("UPDATE users SET state='active' WHERE user_id=?", (user,))
        return connection.execute(
            "INSERT INTO user_accounts(user_id,provider,external_id,valid_from,verification_source) "
            "VALUES (?,'telegram',?,?,'service_members')", (user, str(telegram), boundary),
        ).lastrowid

    @staticmethod
    def _excluded_member_owner(connection, service, name, history):
        """Only the last verified account of the excluded member can return."""
        last = history[-1]
        user = last["user_id"]
        if any(row["user_id"] != user or row["valid_to"] is None for row in history):
            return None
        # Check the latest revision before testing the owner. An earlier match
        # could belong to a namesake, or precede a change in another service.
        exclusion_owner = "e.membership_id" if member_key_migration.installed(connection) else "x.membership_id"
        source = connection.execute(
            "SELECT x.source_id,x.account_id,x.retired_at,m.state,m.local_name,x.membership_id,"
            f"{exclusion_owner} AS excluded_id "
            "FROM identity_sources x JOIN memberships m USING(membership_id,service_id,user_id) "
            "JOIN service_member_exclusions e ON e.service_id=x.service_id AND e.name=? "
            "WHERE x.service_id=? AND x.source_table='service_members' AND x.source_key=json_array(?) "
            "ORDER BY x.source_id DESC LIMIT 1", (name, service, name),
        ).fetchone()
        if (not source or source["account_id"] != last["account_id"] or not source["retired_at"]
                or source["excluded_id"] != source["membership_id"]
                or source["state"] != "inactive" or source["local_name"] != name):
            return None
        if connection.execute(
            "SELECT 1 FROM identity_review WHERE source_id=? AND resolved_at IS NULL "
            "UNION ALL SELECT 1 FROM user_accounts WHERE user_id=? AND provider='telegram' "
            "AND (valid_to IS NULL OR account_id>?) "
            "UNION ALL SELECT 1 FROM identity_sources WHERE user_id=? AND retired_at IS NULL "
            "UNION ALL SELECT 1 FROM memberships WHERE user_id=? AND state!='inactive' "
            "UNION ALL SELECT 1 FROM users WHERE user_id=? AND state!='active'",
            (source["source_id"], user, last["account_id"], user, user, user),
        ).fetchone():
            return None
        return user

    def _prepare_contact_assignment(self, connection, actor, service, name, account, *, allow_return=False):
        """A legacy confirmation can establish a binding, never replace a reviewed account."""
        self._check_initial_binding(connection, service, name, account)
        if not connection.projected:
            return
        if connection.execute(
            "SELECT 1 FROM service_members WHERE service_id=? AND telegram_id=? AND name!=? "
            "UNION ALL SELECT 1 FROM responsible_contacts WHERE service_id=? AND telegram_id=? AND name!=?",
            (service, account, name, service, account, name),
        ).fetchone():
            raise ValueError("Этот аккаунт уже связан с другим участником.")
        member = connection.execute(
            "SELECT r.telegram_id,x.user_id,x.membership_id FROM service_members r "
            "LEFT JOIN identity_sources x ON x.service_id=r.service_id AND x.source_table='service_members' "
            "AND x.source_key=json_array(r.name) AND x.retired_at IS NULL "
            "WHERE r.service_id=? AND r.name=?", (service, name),
        ).fetchone()
        if member and member["telegram_id"] == account:
            return
        history = connection.execute(
            "SELECT account_id,user_id,valid_to FROM user_accounts "
            "WHERE provider='telegram' AND external_id=? ORDER BY account_id", (str(account),),
        ).fetchall()
        # Only an explicit admin confirmation can reopen a closed account.
        # Never let a poll, a pending username or an existing unbound card do it.
        if history and (member or all(row["valid_to"] is not None for row in history)):
            if allow_return and not member:
                owner = self._excluded_member_owner(connection, service, name, history)
                if owner is not None:
                    self._expire_substitute_notices(connection, owner)
                    reopened = self._open_telegram_account(connection, owner, account)
                    self._audit(connection, actor, "team_telegram_returned", service, {
                        "user_id": owner, "before": history[-1]["account_id"], "after": reopened,
                    })
                    return
            raise ValueError("Проверьте привязку аккаунта в веб-карточке «Команда».")
        if member:
            from .team_binding import binding_info
            info = binding_info(self, connection, actor, member["membership_id"])
            if not info["can_bind"] or info["bound"] or len(info["services"]) != 1:
                raise ValueError("Сначала уточните запись участника в составе.")
            self._open_telegram_account(connection, member["user_id"], account)

    def known_telegram_id(self, username: str) -> int | None:
        """Telegram ID по @username — только по наблюдениям бота: кто
        писал боту или отвечал на опрос с этим username (самое свежее).
        Записи, внесённые админом, не в счёт: username мог перейти к
        другому человеку."""
        username = (username or "").strip().lstrip("@").casefold()
        # «~ID» — отметка «без username», не имя.
        if not username or username.startswith("~"):
            return None
        with self._connection() as connection:
            row = connection.execute(
                "SELECT telegram_id FROM ("
                "SELECT telegram_id, seen_at AS seen FROM seen_usernames "
                "WHERE username = :name "
                # Ответ на опрос не в счёт, если позже бот видел у этого
                # ID другой username (человек сменил его).
                "UNION ALL SELECT telegram_id, COALESCE(username_seen_at, answered_at) FROM "
                "readiness_answers AS answer WHERE lower(username) = :name "
                "AND NOT EXISTS (SELECT 1 FROM seen_usernames AS seen "
                "WHERE seen.telegram_id = answer.telegram_id "
                "AND seen.username != :name "
                "AND seen.seen_at > COALESCE(answer.username_seen_at, answer.answered_at))"
                ") ORDER BY seen DESC LIMIT 1",
                {"name": username},
            ).fetchone()
        return row["telegram_id"] if row else None

    def add_username_binding(
        self, actor_id: int, service_id: str, name: str, task: str,
        username: str, tasks=(), *, expected_membership=...,
    ) -> None:
        """Отложенная привязка «имя (задача) → @username»."""
        _validate_positive_id(actor_id, "actor_id")
        name = name.strip() if isinstance(name, str) else ""
        username = (username or "").strip().lstrip("@")
        if not name or not re.fullmatch(
            r"[A-Za-z][A-Za-z0-9_]{4,31}", username
        ):
            raise ValueError("Нужны имя и корректный @username.")
        with self._connection() as connection:
            if connection.projected:
                connection.execute("BEGIN IMMEDIATE")
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            registry_relations.check_card(connection, service_id, name, expected_membership)
            if connection.projected:
                self._check_initial_binding(connection, service_id, name, None)
            # Новая привязка человека заменяет прежние ожидания (любой
            # задачи): иначе старый username мог бы прийти первым.
            self._drop_username_binding(connection, service_id, name)
            values = (service_id, name, task or "", username,
                      json.dumps(list(tasks), ensure_ascii=False), actor_id, _utc_now())
            if member_key_migration.installed(connection):
                owner = delivery_key_migration.binding_owner(connection, service_id, name)
                connection.execute(
                    "INSERT INTO username_bindings (service_id,name,task,username,tasks_json,actor_id,"
                    "created_at,membership_id) VALUES (?,?,?,?,?,?,?,?)", (*values, owner),
                )
            else:
                connection.execute(
                    "INSERT INTO username_bindings (service_id,name,task,username,tasks_json,actor_id,"
                    "created_at) VALUES (?,?,?,?,?,?,?)", values,
                )
            self._audit(
                connection, actor_id, "username_binding_added", service_id,
                {"name": name, "task": task or "", "username": username},
            )

    @staticmethod
    def _pending_bindings(connection, cutoff, predicate="1", params=()):
        """Only requests whose complete task selection still belongs to this generation."""
        for row in connection.execute(
            "SELECT rowid AS locator,* FROM username_bindings WHERE created_at>=? "
            f"AND {predicate} ORDER BY service_id, name, task", (cutoff, *params),
        ):
            issues = delivery_key_migration.binding_issues(connection, row)
            if issues is not None:
                yield row, issues

    def username_binding(self, service_id: str, name: str) -> str | None:
        """@username, который ждёт привязки к человеку (любая задача)."""
        with self._connection() as connection:
            rows = self._pending_bindings(
                connection, _username_binding_cutoff(), "service_id=? AND name=?", (service_id, name),
            )
            return next((row["username"] for row, _ in rows), None)

    def pending_usernames(self) -> set[str]:
        with self._connection() as connection:
            return {row["username"].casefold()
                    for row, _ in self._pending_bindings(connection, _username_binding_cutoff())}

    def take_username_bindings(self, username: str) -> list[dict]:
        """Забирает (и удаляет) действующие привязки этого @username."""
        username = (username or "").strip().lstrip("@").casefold()
        if not username:
            return []
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cutoff = _username_binding_cutoff()
            rows = list(self._pending_bindings(connection, cutoff, "lower(username)=?", (username,)))
            connection.executemany("DELETE FROM username_bindings WHERE rowid=?",
                                   ((row["locator"],) for row, _ in rows))
            connection.execute(
                "DELETE FROM username_bindings WHERE lower(username)=? AND created_at<?", (username, cutoff),
            )
        return [
            {
                "service_id": row["service_id"], "name": row["name"],
                "task": row["task"], "username": row["username"],
                "tasks": json.loads(row["tasks_json"]),
                "actor_id": row["actor_id"],
                **({"membership_id": row["membership_id"], "issue_ids": issues}
                   if "membership_id" in row.keys() else {}),
            }
            for row, issues in rows
        ]

    @staticmethod
    def _drop_username_binding(
        connection: sqlite3.Connection, service_id: str, name: str,
    ) -> None:
        """Человек привязан (или убран) — ожидание по @username не нужно."""
        connection.execute(
            "DELETE FROM username_bindings WHERE service_id = ? AND name = ?",
            (service_id, name),
        )

        if member_key_migration.installed(connection):
            # A reissue can delete and recreate the request before the next projection.
            # Retire this person's direct task and JSON references together.
            connection.execute(
                "UPDATE identity_sources SET retired_at=CURRENT_TIMESTAMP "
                "WHERE service_id=? AND source_table='username_bindings' AND retired_at IS NULL "
                "AND json_extract(source_key,'$[0]')=?",
                (service_id, name),
            )

    def find_service_person_by_username(
        self, service_id: str, username: str
    ) -> dict | None:
        """@username в составе служения или его привязках (без учёта регистра)."""
        username = (username or "").strip().lstrip("@").casefold()
        if not username:
            return None
        with self._connection() as connection:
            self._require_service(connection, service_id)
            row = connection.execute(
                "SELECT name, telegram_id, username FROM service_members "
                "WHERE service_id = ? AND telegram_id IS NOT NULL "
                "AND lower(username) = ? ORDER BY in_list DESC, rowid LIMIT 1",
                (service_id, username),
            ).fetchone() or connection.execute(
                "SELECT name, telegram_id, username FROM responsible_contacts "
                "WHERE service_id = ? AND lower(username) = ? "
                "ORDER BY updated_at DESC LIMIT 1",
                (service_id, username),
            ).fetchone()
        return dict(row) if row else None

    def validate_replacement_request(self, poll: dict, *, connection=None) -> None:
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            request = connection.execute(
                "SELECT service_id, event_date, task, old_name, created_at "
                f"FROM replacement_polls WHERE poll_id=? AND {self._current_poll_task_sql(connection)}",
                (poll["poll_id"],),
            ).fetchone()
            if request is None or any(
                request[key] != poll[key]
                for key in ("service_id", "event_date", "task", "old_name")
            ):
                raise StaleReplacementRequest("Запрос замены больше не актуален.")
            day = date.fromisoformat(request["event_date"])
            plans = connection.execute(
                "SELECT approved_at FROM schedule_plans WHERE service_id=? "
                "AND approved_json IS NOT NULL AND month BETWEEN ? AND ?",
                (request["service_id"], (day - timedelta(days=6)).strftime("%Y-%m"),
                 (day + timedelta(days=6)).strftime("%Y-%m")),
            ).fetchall()
            for plan in plans:
                if plan["approved_at"] and not _timestamp_after(
                    request["created_at"], plan["approved_at"]
                ):
                    raise StaleReplacementRequest(
                        "График изменился после начала поиска замены. "
                        "Проверьте назначения и начните поиск заново."
                    )

    @staticmethod
    def _check_replacement_approvals(connection, service_id, expected):
        for month, stamp in (expected or {}).items():
            row = connection.execute(
                "SELECT approved_at FROM schedule_plans WHERE service_id=? AND month=?", (service_id, month),
            ).fetchone()
            if (row[0] if row else None) != stamp:
                raise StaleTogetherConfirmation("График изменился.")

    def set_replacement(
        self,
        service_id: str,
        event_date: str,
        task: str,
        old_name: str,
        new_name: str,
        telegram_id: int | None,
        username: str,
        source: str,
        created_by: int | None,
        expect_current: bool = False,
        request_id: str | None = None,
        on_max_error: Callable[[Exception], None] | None = None,
        on_max_queued: Callable[[int], None] | None = None,
        expected_together: dict | None = None,
        claim_request: bool = False,
        confirm_substitute: bool = False,
        notices=(),
        old_telegram_id=NO_REPLACEMENT_PREVIEW,
        expected_approvals: dict | None = None,
    ) -> bool:
        """Замена на одну дату.

        expect_current — заменённый ещё стоит в задаче (его не заменили,
        пока админ выбирал); иначе возвращается False. Заменяющий из
        состава служения (есть в составе или привязках) получает привязку к
        задаче под этим именем — для упоминаний и личных напоминаний.
        Участник чата не из состава указывается только по имени.
        on_max_error включает подготовку публикации MAX и сообщает о её сбое."""
        date.fromisoformat(event_date)
        if source not in {"poll", "admin"}:
            raise ValueError("Некорректный источник замены")
        if not new_name or not old_name or new_name == old_name:
            raise ValueError("Некорректная замена")
        if telegram_id is not None:
            _validate_positive_id(telegram_id, "telegram_id")
        username = (username or "").strip().lstrip("@")
        with self._connection(actor=created_by, origin="replacement") as connection:
            # Проверка и запись — одной транзакцией: два подтверждения
            # подряд не назначат замену дважды.
            connection.execute("BEGIN IMMEDIATE")
            self._require_service(connection, service_id)
            self._check_replacement_approvals(connection, service_id, expected_approvals)
            self.check_together_revision(service_id, expected_together, connection=connection)
            now = _utc_now()
            if request_id is not None:
                self.validate_replacement_request(
                    {"poll_id": request_id, "service_id": service_id,
                     "event_date": event_date, "task": task, "old_name": old_name},
                    connection=connection,
                )
            resolved = self._replacement_source(
                connection, service_id, event_date, task, old_name, expect_current,
            )
            if resolved is None:
                return False
            source_sunday, matched, active = resolved
            if old_telegram_id is not NO_REPLACEMENT_PREVIEW:
                people = self.readiness_people(service_id, connection=connection)
                keys = self.replacement_old_keys(
                    service_id, event_date, task, old_name, connection=connection,
                    people=people, allow_unscheduled=True, expected_id=old_telegram_id,
                )
                if len(keys) != 1:
                    return False
            errors = self.replacement_assignment_errors(
                service_id, event_date, task, old_name, new_name,
                connection=connection, telegram_id=telegram_id,
            )
            if _REPLACEMENT_NAME_CONFLICT in errors:
                raise ValueError(_REPLACEMENT_NAME_CONFLICT)
            if errors:
                raise ValueError(
                    "\n".join(errors)
                    + "\nСначала назначьте дополнительную обязанность другому участнику смены."
                )
            if claim_request:
                if request_id is None:
                    raise ValueError("Не указан запрос замены")
                self._retain_replacement_poll_stop(connection, request_id)
                claimed = connection.execute(
                    "UPDATE replacement_polls SET filled=1, status='closed' "
                    "WHERE poll_id=? AND filled=0", (request_id,),
                )
                if not claimed.rowcount:
                    return False
            max_source = self._previous_max_schedule(
                connection, service_id, source_sunday, on_max_error,
            ) if matched else None
            saved = self._store_replacement(
                connection, service_id, event_date, task, old_name, new_name, telegram_id, username,
                source, created_by, now, source_sunday, confirm_substitute, notices,
            )
            self._record_replacement_notices(connection, notices, replacement=saved)
            same_assignment = any(
                row["task"] == task and row["old_name"] == old_name
                and row["new_name"] == new_name and row["source_sunday"] == source_sunday
                for row in active
            )
            if max_source is not None and not same_assignment:
                self._queue_max_replacement(
                    connection, service_id, saved, max_source, on_max_error, on_max_queued,
                )
        return True

    def validate_replacement_batch(self, service_id, changes, *, connection=None):
        """Check the final assignments for each day, never a partial exchange."""
        from .readiness import week_bundles
        from .schedule_plan import busy_on

        if not changes:
            raise ValueError("Нет назначений для замены.")
        if connection is None:
            with self._connection() as db:
                db.execute("BEGIN")
                return self.validate_replacement_batch(service_id, changes, connection=db)
        people = self.readiness_people(service_id, connection=connection)
        by_key = {person["key"]: person for person in people}
        # A task contact may have another name than the one readiness_people
        # keeps when it merges several bindings to the same Telegram account.
        aliases = {
            (row["telegram_id"], row["name"], row["task"])
            for row in connection.execute(
                "SELECT telegram_id, name, task FROM responsible_contacts WHERE service_id=? "
                "UNION ALL SELECT telegram_id, name, NULL FROM service_members "
                "WHERE service_id=? AND telegram_id IS NOT NULL", (service_id, service_id),
            )
        }
        bundles = week_bundles(self, service_id, people)
        by_day = {}
        for change in changes:
            by_day.setdefault(change["event_date"].isoformat(), []).append(change)
        final = {}
        for day, entries in by_day.items():
            tasks = self.manual_replacement_tasks(service_id, day, connection=connection)
            before = self.effective_assignments(service_id, day, connection=connection, keyed=True)
            displayed = self.effective_assignments(service_id, day, connection=connection, keyed=False)
            after = before.copy()
            incoming = {}
            for entry in entries:
                task, old_name, substitute = entry["task"], entry["old_name"], entry["substitute"]
                if task in incoming:
                    raise ValueError(f"{day} · {task}: задача выбрана дважды.")
                old_keys = self.replacement_old_keys(
                    service_id, day, task, old_name, connection=connection,
                    people=people, assigned=before, displayed=displayed,
                    expected_id=entry.get("old_telegram_id", NO_REPLACEMENT_PREVIEW),
                )
                if (entry.get("expected_tasks", tasks) != tasks
                        or entry.get("expected_assignments", before) != before
                        or len(old_keys) != 1 or entry.get("old_key", old_keys[0]) != old_keys[0]):
                    raise StaleReplacementRequest("Назначения или правила изменились. Проверьте график заново.")
                telegram_id = substitute.get("telegram_id")
                if telegram_id is not None:
                    _validate_positive_id(telegram_id, "telegram_id")
                matches = [
                    person["key"] for person in people
                    if person["in_roster"] and person["telegram_id"] == telegram_id and task in person["tasks"]
                    and (person["name"] == substitute["name"]
                         or (telegram_id, substitute["name"], task) in aliases
                         or (telegram_id, substitute["name"], None) in aliases)
                ]
                if len(matches) != 1:
                    raise ValueError(
                        f"{day} · {task}: у участника нет допуска к задаче "
                        "или изменился его аккаунт. Проверьте состав служения."
                    )
                key = matches[0]
                if old_name == substitute["name"] or key in before[task]:
                    raise ValueError(f"{day} · {task}: участник уже назначен на эту задачу.")
                if substitute["name"] in displayed.get(task, ()) or any(
                    by_key.get(current, {}).get("name", current) == substitute["name"]
                    for current in before[task]
                ):
                    raise ValueError(f"{day} · {task}: {_REPLACEMENT_NAME_CONFLICT}")
                incoming[task] = key
                after[task] = [key if person == old_keys[0] else person for person in before[task]]
            errors = self._replacement_dependency_errors(
                service_id, day, tasks, people, before, after, incoming.keys(), connection=connection,
            )
            if errors:
                raise ValueError("\n".join(errors))
            for task, key in incoming.items():
                busy = busy_on({"tasks": tasks, "slots": {day: after}}, day, task, bundles)
                if key in busy:
                    raise ValueError(f"{day} · {task}: участник занят на задаче «{busy[key]}».")
            final[day] = after
        return final

    def set_replacement_batch(
        self, service_id, changes, *, actor_id, expected_together=None,
        notices=(), individual_notices=(), on_max_error=None, on_max_queued=None,
        require_active=False, expected_editor: tuple[str, str] | None = None, expected_approvals=None,
    ) -> list[str] | None:
        """Return polls to stop, or None if only obsolete manual requests were retired."""
        with self._connection(actor=actor_id, origin="exchange") as connection:
            connection.execute("BEGIN IMMEDIATE")
            if expected_editor is not None:
                # The roster can change after the preview, even without any
                # change to displayed names, assignments or Telegram accounts.
                from .schedule_editor import require_editor_version
                month, version = expected_editor
                require_editor_version(self, actor_id, service_id, month, version, connection=connection)
            elif require_active:
                self.require_active_service_editor(actor_id, service_id, connection=connection)
            else:
                self._require_service(connection, service_id)
                self._require_service_editor(connection, actor_id, service_id)
            self._check_replacement_approvals(connection, service_id, expected_approvals)
            self.check_together_revision(service_id, expected_together, connection=connection)
            final = self.validate_replacement_batch(service_id, changes, connection=connection)
            previous, sources, polls, obsolete = {}, [], [], []
            for change in changes:
                day = change["event_date"].isoformat()
                task, old = change["task"], change["old_name"]
                source = self._replacement_source(connection, service_id, day, task, old, True)
                if not source or not source[1]:
                    raise StaleReplacementRequest("Назначение изменилось. Проверьте график заново.")
                sunday = source[0]
                sources.append(sunday)
                if sunday[:7] not in previous:
                    previous[sunday[:7]] = self._previous_max_schedule(
                        connection, service_id, sunday, on_max_error,
                    )
                rows = connection.execute(
                    "SELECT * FROM replacement_polls WHERE service_id=? AND event_date=? "
                    f"AND task=? AND old_name=? AND filled=0 AND {self._current_poll_task_sql(connection)}",
                    (service_id, day, task, old),
                ).fetchall()
                for poll in rows:
                    try:
                        self.validate_replacement_request(poll, connection=connection)
                    except StaleReplacementRequest:
                        if poll["status"] != "closed" or poll["message_id"]:
                            raise
                        obsolete.append((poll["poll_id"],))
                        continue
                    polls.append(poll["poll_id"])
            if obsolete:
                # Manual requests have no close timer. Retire only these rows
                # after all the checks, leaving every assignment and live poll intact.
                connection.executemany("UPDATE replacement_polls SET filled=1 WHERE poll_id=?", obsolete)
                return None
            for poll_id in polls:
                self._retain_replacement_poll_stop(connection, poll_id)
                connection.execute(
                    "UPDATE replacement_polls SET filled=1, status='closed' WHERE poll_id=?", (poll_id,),
                )
            now, saved = _utc_now(), []
            for index, (change, sunday) in enumerate(zip(changes, sources)):
                substitute = change["substitute"]
                personal = individual_notices[index] if individual_notices else ()
                row = self._store_replacement(
                    connection, service_id, change["event_date"].isoformat(), change["task"],
                    change["old_name"], substitute["name"], substitute.get("telegram_id"),
                    (substitute.get("username") or "").strip().lstrip("@"),
                    "admin", actor_id, now, sunday, True, personal,
                )
                self._record_replacement_notices(connection, personal, replacement=row)
                saved.append(row)
            for day, expected in final.items():
                if self.effective_assignments(service_id, day, keyed=True, connection=connection) != expected:
                    raise ValueError("Не удалось однозначно применить замены. Проверьте назначения.")
            self._record_replacement_notices(
                connection, [{**notice, "batch_replacements": saved[1:]} for notice in notices],
                replacement=saved[0],
            )
            # MAX publishes a complete month. Compare once before the exchange,
            # and queue only the final snapshot for each affected month.
            for month, snapshot in previous.items():
                if snapshot is not None:
                    sample = next(row for row in saved if row["source_sunday"][:7] == month)
                    self._queue_max_replacement(
                        connection, service_id, sample, snapshot, on_max_error, on_max_queued,
                    )
        return polls

    def _replacement_source(self, connection, service_id, event_date, task, old_name, expect_current):
        active = self.list_replacements(
            service_id, event_date, connection=connection, include_source=True,
        )
        if expect_current and is_replaced(active, task, old_name):
            return None
        blocks = self._replacement_blocks(connection, service_id, event_date)
        candidates = {
            sunday: entry for (name, sunday), entry in blocks.items() if name == task
        }
        matching = {
            sunday for sunday, entry in candidates.items() if old_name in entry["names"]
        }
        matching.update(
            row["source_sunday"] for row in active
            if row["task"] == task and row["new_name"] == old_name
            and row["source_sunday"] in candidates
        )
        if expect_current and not matching:
            day = date.fromisoformat(event_date)
            approved = connection.execute(
                "SELECT 1 FROM schedule_plans WHERE service_id=? "
                "AND approved_json IS NOT NULL AND month BETWEEN ? AND ? LIMIT 1",
                (service_id, (day - timedelta(days=6)).strftime("%Y-%m"),
                 (day + timedelta(days=6)).strftime("%Y-%m")),
            ).fetchone()
            if approved:
                return None
        if len(matching) > 1 or (not matching and len(candidates) > 1):
            raise ValueError(
                "Не удалось определить неделю замены. Проверьте назначения "
                "и выберите задачу с однозначной датой."
            )
        source_sunday = (
            next(iter(matching)) if matching else
            next(iter(candidates)) if candidates else None
        )
        existing = connection.execute(
            "SELECT source_sunday, created_at FROM service_replacements "
            "WHERE service_id=? AND event_date=? AND task=? AND old_name=?",
            (service_id, event_date, task, old_name),
        ).fetchone()
        if existing and existing["source_sunday"] and existing["source_sunday"] != source_sunday:
            old_block = candidates.get(existing["source_sunday"])
            if old_block and (
                not old_block["approved_at"]
                or _timestamp_after(existing["created_at"], old_block["approved_at"])
            ):
                raise ValueError(
                    "Для другой недели уже существует замена этого участника. "
                    "Уточните даты задачи перед новой заменой."
                )
        return source_sunday, source_sunday in matching, active

    def _store_replacement(
        self, connection, service_id, event_date, task, old_name, new_name, telegram_id,
        username, source, created_by, now, source_sunday, confirm_substitute, notices,
    ):
        connection.execute(
            "INSERT INTO service_replacement_history "
            "SELECT service_id,event_date,task,old_name,new_name,telegram_id,"
            "username,source,created_by,created_at,source_sunday FROM service_replacements "
            "WHERE service_id=? AND event_date=? AND task=? AND old_name=?",
            (service_id, event_date, task, old_name),
        )
        # Allocate in the same transaction, including when a previous
        # replacement is overwritten. Clock changes must not reorder a chain.
        connection.execute(
            "INSERT INTO runtime_counters(name,next_value) VALUES ('replacement_revision',1) "
            "ON CONFLICT(name) DO UPDATE SET next_value=next_value+1"
        )
        connection.execute(
            """
            INSERT INTO service_replacements (rowid,
                service_id, event_date, task, old_name, new_name,
                telegram_id, username, source, created_by, created_at, source_sunday, revision
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                      (SELECT next_value FROM runtime_counters WHERE name='replacement_revision'))
            ON CONFLICT(rowid)
            DO UPDATE SET new_name = excluded.new_name,
                          telegram_id = excluded.telegram_id,
                          username = excluded.username,
                          source = excluded.source,
                          created_by = excluded.created_by,
                          created_at = excluded.created_at,
                          source_sunday = excluded.source_sunday,
                          revision = excluded.revision
            """,
            (
                delivery_key_migration.existing(connection, "service_replacements", service_id, event_date, task, old_name),
                service_id, event_date, task, old_name, new_name,
                telegram_id, username, source, created_by, now, source_sunday,
            ),
        )
        known = telegram_id is not None and connection.execute(
            "SELECT 1 FROM service_members WHERE service_id = ? "
            "AND telegram_id = ? UNION SELECT 1 FROM responsible_contacts "
            "WHERE service_id = ? AND telegram_id = ? LIMIT 1",
            (service_id, telegram_id, service_id, telegram_id),
        ).fetchone() is not None
        if known:
            actor = created_by or connection.execute(
                "SELECT telegram_id FROM super_admins "
                "ORDER BY created_at LIMIT 1"
            ).fetchone()["telegram_id"]
            connection.execute(
                """
                INSERT OR IGNORE INTO responsible_contacts (rowid,
                    service_id, task, name, telegram_id, username,
                    updated_by, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    delivery_key_migration.contact_row(connection, service_id, task, new_name, telegram_id),
                    service_id, task, new_name, telegram_id, username,
                    actor, now,
                ),
            )
        if confirm_substitute and telegram_id is not None:
            try:
                self.set_confirmation(service_id, event_date, task, telegram_id, "confirmed",
                                      connection=connection)
            except (PermissionError, ValueError):
                pass  # A volunteer outside the roster has no personal confirmation.
        source_kind = None
        if notices and source_sunday:
            from .schedule_plan import _approved_range_window

            # Save provenance in the notice transaction. The approval and
            # weekly report may both have disappeared by delivery time.
            plan = self.get_schedule_plan(service_id, source_sunday[:7], connection=connection)
            window = _approved_range_window(plan, date.fromisoformat(source_sunday))
            source_kind = "range" if window is not None else "ordinary"
        return {
            "event_date": event_date, "task": task, "old_name": old_name,
            "new_name": new_name, "telegram_id": telegram_id,
            "created_at": now, "source_sunday": source_sunday, "source_kind": source_kind,
        }

    def _previous_max_schedule(self, connection, service_id, source_sunday, on_max_error):
        max_source = None
        if on_max_error is not None:
            try:
                month = source_sunday[:7]
                previous = self.max_schedule_publication(service_id, month, connection=connection)
                if previous is not None:
                    signature, _, _ = self._max_replacement_snapshot(
                        connection, service_id, month, previous_signature=previous["signature"],
                    )
                    if signature == previous["signature"].partition(":")[0]:
                        max_source = previous
                    else:
                        on_max_error(MaxScheduleNeedsRepublish(
                            "График изменился. Опубликуйте утверждённый график в MAX вручную."
                        ))
            except Exception as exc:
                on_max_error(exc)
        return max_source

    def _queue_max_replacement(self, connection, service_id, saved, max_source, on_max_error, on_max_queued):
        # Снимок MAX читает весь месяц. Ошибка на другой неделе
        # не должна откатывать назначение или его привязку.
        connection.execute("SAVEPOINT max_replacement_publication")
        try:
            queued_id = self._record_max_replacement(
                connection, service_id, saved["source_sunday"][:7], saved["event_date"],
                saved["task"], saved["old_name"], saved["new_name"], max_source,
            )
            if queued_id is not None and on_max_queued is not None:
                on_max_queued(queued_id)
        except Exception as exc:
            connection.execute("ROLLBACK TO max_replacement_publication")
            on_max_error(exc)
        finally:
            connection.execute("RELEASE max_replacement_publication")

    def _max_replacement_snapshot(self, connection, service_id, month, *, previous_signature=None):
        from .schedule_plan import max_schedule_version, visible_schedule

        row = connection.execute(
            "SELECT * FROM schedule_plans WHERE service_id=? AND month=?", (service_id, month),
        ).fetchone()
        plan = visible_schedule(self, self._schedule_plan(row), connection=connection)
        people = self.readiness_people(service_id, connection=connection)
        signature, assignments = max_schedule_version(
            self, plan, people, connection=connection, previous_signature=previous_signature,
        )
        return signature, assignments, (plan, people)

    def _record_max_replacement(self, connection, service_id, month, event_date, task, old_name, new_name, previous):
        from .readiness import phrase
        from .schedule_plan import max_approved_range_text, max_assignment_body, max_text_signature, schedule_note_days

        chat = connection.execute(
            "SELECT c.chat_id FROM max_group_chats c JOIN services s ON s.id=c.service_id "
            "WHERE c.service_id=? AND s.enabled=1 AND s.archived=0",
            (service_id,),
        ).fetchone()
        if chat is None:
            return
        signature, assignments, (plan, people) = self._max_replacement_snapshot(
            connection, service_id, month, previous_signature=previous["signature"],
        )
        text = max_approved_range_text(self, plan, people, connection=connection)
        if text is None:
            names = self.service_display_names(service_id, connection=connection)
            settings = self.get_readiness_settings(service_id, connection=connection)
            text = max_assignment_body(
                service_id, assignments, names,
                schedule_labels=plan["schedule_labels"], empty=phrase(settings, "empty"),
                notes_by_day=plan.get("schedule_notes"), source_days=plan["approved"],
                source_tasks=plan.get("approved_tasks") or (),
            )
        signature = max_text_signature(signature, text)
        return self._record_max_schedule(
            connection, service_id, month,
            MaxSchedulePublication(
                chat["chat_id"], signature, previous["signature"] if previous else None, assignments,
                note_days=schedule_note_days(plan, assignments),
                replacement={
                    "month": month, "assignments": assignments, "previous": previous,
                    "event_date": event_date, "task": task, "old_name": old_name, "new_name": new_name,
                    "text": text,
                },
            ),
        )

    def _replacement_blocks(self, connection, service_id: str, event_date: str):
        from .schedule_plan import plan_events

        day = date.fromisoformat(event_date)
        people = self.readiness_people(service_id, connection=connection)
        rows = connection.execute(
            "SELECT * FROM schedule_plans WHERE service_id=? AND approved_json IS NOT NULL "
            "AND month BETWEEN ? AND ?",
            (service_id, (day - timedelta(days=6)).strftime("%Y-%m"),
             (day + timedelta(days=6)).strftime("%Y-%m")),
        ).fetchall()
        blocks = {}
        for row in rows:
            plan = self._schedule_plan(row)
            for sunday, slots in plan["approved"].items():
                block = {**plan, "approved": {sunday: slots}}
                for event in plan_events(block, people):
                    if event.event_date != day:
                        continue
                    for assignment in event.assignments:
                        key = assignment.task, sunday
                        entry = blocks.setdefault(
                            key, {"approved_at": plan["approved_at"], "names": set()},
                        )
                        entry["names"].add(assignment.name)
        return blocks

    def replacement_date_reapproved(
        self, reminder: dict, event_date: date, saved_weeks: tuple[list[str], int] | None = None,
    ) -> bool:
        """A shifted task date can disappear entirely from its Sunday's plan."""
        service_id = reminder["service_id"]
        period = {**reminder, "task_day": None}
        sundays = {
            (event_date + timedelta(days=offset)).isoformat()
            for offset in range(-6, 7) if (event_date.weekday() + offset) % 7 == 6
        }
        eligible = {day for day in sundays if in_reminder_period(date.fromisoformat(day), period)}
        possible_months = {sunday[:7] for sunday in sundays}
        with self._connection(notify=False) as connection:
            if saved_weeks is not None:
                sources, assigned_revision = saved_weeks
                if not sources or not set(sources) <= eligible:
                    return False
                return all(
                    connection.execute(
                        "SELECT 1 FROM schedule_plans WHERE service_id=? AND month=? "
                        "AND approved_json IS NOT NULL AND reminder_revision>?",
                        (service_id, month, assigned_revision),
                    ).fetchone() is not None
                    for month in {source[:7] for source in sources}
                )
            rows = connection.execute(
                "SELECT source_sunday, revision, approval_revision, created_at FROM service_replacements "
                "WHERE service_id=? AND event_date=? AND task=?",
                (service_id, event_date.isoformat(), reminder["task"]),
            ).fetchall()
            plans = {}
            for row in rows:
                source = row["source_sunday"]
                if source is None:
                    # A legacy row cannot establish which week was in scope.
                    if eligible != sundays:
                        continue
                    if len(possible_months) != 1:
                        return False
                    month = next(iter(possible_months))
                elif source not in eligible:
                    continue
                else:
                    month = source[:7]
                if row["approval_revision"] <= row["revision"]:
                    return False
                if month not in plans:
                    plans[month] = self.get_schedule_plan(service_id, month, connection=connection)
                plan = plans[month]
                if not plan or plan["approved"] is None:
                    return False
                # Legacy rows are marked for recheck within six days of any
                # reapproved month, even when it owns neither possible Sunday.
                if source is None and (
                    not plan["approved_at"] or _timestamp_after(row["created_at"], plan["approved_at"])
                ):
                    return False
            return bool(plans)

    def list_replacements(self, service_id: str, event_date: str, *,
                          connection=None, source_sunday: str | None = None,
                          include_source: bool = False) -> list[dict]:
        """Замены на дату в порядке назначения (цепочки применяются по
        очереди)."""
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            rows = connection.execute(
                "SELECT task, old_name, new_name, telegram_id, username, "
                "source, created_at, source_sunday FROM service_replacements "
                "WHERE service_id = ? AND event_date = ? "
                "ORDER BY revision, created_at, rowid",
                (service_id, event_date),
            ).fetchall()
            if not rows:
                return []
            blocks = self._replacement_blocks(connection, service_id, event_date)
            day = date.fromisoformat(event_date)
            sunday_months = {
                (day + timedelta(days=offset)).strftime("%Y-%m")
                for offset in range(-6, 7)
                if (day + timedelta(days=offset)).weekday() == 6
            }
            approvals = {
                row["month"]: row["approved_at"]
                for row in connection.execute(
                    "SELECT month, approved_at FROM schedule_plans "
                    "WHERE service_id=? AND approved_json IS NOT NULL "
                    "AND month BETWEEN ? AND ?",
                    (service_id, min(sunday_months), max(sunday_months)),
                )
                if row["month"] in sunday_months and row["approved_at"]
            }
        owners = {}
        effective = {key: set(entry["names"]) for key, entry in blocks.items()}
        result = []
        for row in rows:
            item = dict(row)
            task = item["task"]
            candidates = {
                sunday: entry for (name, sunday), entry in blocks.items() if name == task
            }
            owner = item["source_sunday"]
            if owner is None and sunday_months <= approvals.keys() and all(
                not _timestamp_after(item["created_at"], approvals[month])
                for month in sunday_months
            ):
                continue
            if owner is None and candidates:
                if any(
                    month not in approvals
                    or _timestamp_after(approvals[month], item["created_at"])
                    for month in sunday_months
                    if all(sunday[:7] != month for sunday in candidates)
                ) and any(
                    not entry["approved_at"]
                    or _timestamp_after(item["created_at"], entry["approved_at"])
                    for entry in candidates.values()
                ):
                    raise ReplacementResolutionError(
                        "Не удалось определить неделю старой замены после утверждения. "
                        "Проверьте назначения и замену в графике служения."
                    )
                if len(candidates) > 1 and any(
                    entry["approved_at"]
                    and not _timestamp_after(item["created_at"], entry["approved_at"])
                    for entry in candidates.values()
                ):
                    raise ReplacementResolutionError(
                        "Не удалось определить неделю старой замены после утверждения. "
                        "Проверьте назначения и замену в графике служения."
                    )
                matching = {
                    sunday for sunday, entry in candidates.items()
                    if item["old_name"] in entry["names"]
                }
                previous = owners.get((task, item["old_name"]))
                if previous:
                    matching.add(previous)
                if len(matching) == 1:
                    owner = next(iter(matching))
                elif not matching and len(candidates) == 1:
                    owner = next(iter(candidates))
                else:
                    raise ReplacementResolutionError(
                        "Не удалось определить неделю сохранённой замены. "
                        "Проверьте назначения и замену в графике служения."
                    )
            current = candidates.get(owner)
            if owner and current is None:
                continue
            if (current and current["approved_at"]
                    and not _timestamp_after(item["created_at"], current["approved_at"])):
                continue
            if owner:
                if any(
                    block_task == task and sunday != owner
                    and item["old_name"] in names
                    for (block_task, sunday), names in effective.items()
                ):
                    raise ReplacementResolutionError(
                        "Не удалось безопасно применить замену: участник назначен "
                        "на ту же задачу в другой неделе. Проверьте график."
                    )
                names = effective[(task, owner)]
                names.discard(item["old_name"])
                names.add(item["new_name"])
                owners[(task, item["new_name"])] = owner
            if source_sunday is not None and owner and owner != source_sunday:
                continue
            replacement = {
                key: item[key] for key in
                ("task", "old_name", "new_name", "telegram_id", "username", "source")
            }
            if include_source:
                replacement["source_sunday"] = owner
            result.append(replacement)
        return result

    def set_group_reminder_period(
        self,
        actor_id: int,
        reminder_id: int,
        active_from: date | None,
        active_until: date | None,
        *,
        today: date,
        period_end_offset: int | None = None,
    ) -> None:
        """Период напоминания по датам воскресений «с — по» (этап 4.2).

        today — сегодняшняя дата в часовом поясе бота.

        None — без границы. Вне периода напоминание не отправляется,
        после окончания выключается (disable_expired_group_reminders).
        period_end_offset — день события последней недели, если он отличается
        от дня задачи."""
        _validate_positive_id(actor_id, "actor_id")
        _validate_positive_id(reminder_id, "reminder_id")
        for bound in (active_from, active_until):
            if bound is not None and (
                not isinstance(bound, date) or bound.weekday() != 6
            ):
                raise ValueError("Границы периода — даты воскресений.")
        if period_end_offset is not None and (
            type(period_end_offset) is not int
            or not -6 <= period_end_offset <= 6
        ):
            raise ValueError("Смещение окончания периода вне диапазона.")
        if active_from and active_until and active_from > active_until:
            raise ValueError("Начало периода позже окончания.")
        with self._connection() as connection:
            row = connection.execute(
                f"SELECT {_GROUP_REMINDER_COLUMNS} "
                f"FROM {reminder_issues.source(connection)} WHERE g.id = ?",
                (reminder_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Групповое напоминание больше не существует.")
            self._require_service_editor(connection, actor_id, row["service_id"])
            # Неделя окончания может идти до дня задачи или начала диапазона.
            default_offset = reminder_day_offset(dict(row))
            if active_until is not None and active_until + timedelta(
                days=(
                    default_offset if period_end_offset is None
                    else period_end_offset
                )
            ) < today:
                raise ValueError("Окончание периода уже прошло.")
            values = (
                active_from.isoformat() if active_from else None,
                active_until.isoformat() if active_until else None,
            )
            if row["enabled"]:
                # Новый период не должен пересечься с включённым напоминанием
                # той же задачи на то же время.
                self._ensure_group_schedule_unique(
                    connection, row["service_id"], row["reminder_days"],
                    row["reminder_time"], False, excluding_id=reminder_id,
                    enabled_only=True, task=row["task"],
                    period={"active_from": values[0], "active_until": values[1]},
                )
            connection.execute(
                "UPDATE group_reminders SET active_from = ?, active_until = ? "
                "WHERE id = ?",
                (*values, reminder_id),
            )
            self._audit(
                connection, actor_id, "group_reminder_period",
                row["service_id"],
                {
                    "reminder_id": reminder_id,
                    "active_from": values[0],
                    "active_until": values[1],
                },
            )

    def disable_expired_group_reminders(
        self,
        today: date,
        period_end_offsets: dict[int, int | None] | None = None,
    ) -> list[int]:
        """Выключает завершённые напоминания. Смещение None откладывает проверку."""
        offsets = period_end_offsets or {}
        with self._connection() as connection:
            ids = [
                row["id"]
                for row in connection.execute(
                    f"SELECT {_GROUP_REMINDER_COLUMNS} "
                    f"FROM {reminder_issues.source(connection)} WHERE g.enabled = 1 "
                    "AND g.active_until IS NOT NULL",
                )
                if offsets.get(row["id"], 0) is not None
                and date.fromisoformat(row["active_until"]) + timedelta(
                    days=offsets.get(
                        row["id"], reminder_day_offset(dict(row)),
                    )
                ) < today
            ]
            connection.executemany(
                "UPDATE group_reminders SET enabled = 0 WHERE id = ?",
                [(reminder_id,) for reminder_id in ids],
            )
        return ids

    @staticmethod
    def _require_reminder_task(
        connection: sqlite3.Connection, service_id: str, task: str | None,
        *, issue_id: int | None = None,
    ) -> None:
        if task is None:
            if issue_id is not None:
                raise ValueError("Выберите задачу.")
            return
        column, key = registry_relations.task_key(connection, service_id, task, issue_id)
        if connection.execute(
            f"SELECT 1 FROM service_tasks WHERE service_id=? AND {column}=? AND enabled=1",
            (service_id, key),
        ).fetchone() is None:
            raise ValueError(f"Задача «{task}» не из списка служения.")

    def set_group_reminder_task(
        self, actor_id: int, reminder_id: int, task: str | None, *, issue_id: int | None = None,
    ) -> None:
        """Задача напоминания: только её ответственные; None — все задачи."""
        _validate_positive_id(actor_id, "actor_id")
        _validate_positive_id(reminder_id, "reminder_id")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT service_id, task, enabled, reminder_days, reminder_time, "
                "active_from, active_until FROM group_reminders WHERE id = ?",
                (reminder_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Групповое напоминание больше не существует.")
            self._require_service_editor(connection, actor_id, row["service_id"])
            self._require_reminder_task(connection, row["service_id"], task, issue_id=issue_id)
            if task is None:
                body = connection.execute(
                    "SELECT body FROM group_reminders WHERE id = ?",
                    (reminder_id,),
                ).fetchone()["body"]
                if body is not None:
                    self._validate_group_reminder_values(
                        row["reminder_days"], row["reminder_time"], body
                    )
            if row["enabled"]:
                # Иначе в один слот попали бы два включённых напоминания
                # одной задачи (или два общих).
                self._ensure_group_schedule_unique(
                    connection,
                    row["service_id"],
                    row["reminder_days"],
                    row["reminder_time"],
                    False,
                    excluding_id=reminder_id,
                    enabled_only=True,
                    task=task,
                    period=dict(row),
                )
            connection.execute(
                "UPDATE group_reminders SET task = ? WHERE id = ?",
                (task, reminder_id),
            )
            self._audit(
                connection, actor_id, "group_reminder_task_updated",
                row["service_id"], {"reminder_id": reminder_id, "task": task},
            )

    def set_service_default_template(
        self, actor_id: int, service_id: str, template: str | None, *, connection=None) -> None:
        _validate_positive_id(actor_id, "actor_id")
        if template is not None:
            if not isinstance(template, str) or not template.strip():
                raise ValueError("Текст группового шаблона не может быть пустым")
            validate_notification_template(
                template,
                GENERAL_GROUP_TEMPLATE_FIELDS,
                "Шаблон группового уведомления",
            )
            template = template.strip()
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            self._require_service(connection, service_id)
            self._require_service_editor(connection, actor_id, service_id)
            connection.execute(
                "UPDATE services SET group_template = ? WHERE id = ?",
                (template, service_id),
            )
            self._audit(
                connection,
                actor_id,
                "service_default_template_updated",
                service_id,
                {"is_custom": template is not None},
            )

    def set_service_personal_templates(
        self, actor_id: int, service_id: str, templates: dict[str, str], *, connection=None) -> None:
        _validate_positive_id(actor_id, "actor_id")
        self._validate_personal_templates(templates)
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            self._require_service(connection, service_id)
            self._require_service_editor(connection, actor_id, service_id)
            connection.execute(
                "UPDATE services SET personal_templates_json = ? WHERE id = ?",
                (
                    json.dumps(templates, ensure_ascii=False, sort_keys=True),
                    service_id,
                ),
            )
            self._audit(
                connection,
                actor_id,
                "service_personal_templates_updated",
                service_id,
                {"templates": templates},
            )

    @staticmethod
    def _validate_group_reminder_values(
        days: int, time: str, body: str | None, task: str | None = None
    ) -> None:
        if isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= 6:
            raise ValueError("Число дней должно быть от 0 до 6.")
        if not isinstance(time, str) or not re.fullmatch(
            r"(?:[01]\d|2[0-3]):[0-5]\d", time
        ):
            raise ValueError("Время должно быть в формате HH:MM.")
        if body is not None:
            if not isinstance(body, str) or not body.strip():
                raise ValueError("Текст группового напоминания не может быть пустым.")
            validate_notification_template(
                body,
                GROUP_TEMPLATE_FIELDS if task else GENERAL_GROUP_TEMPLATE_FIELDS,
                "Текст группового напоминания",
            )

    @staticmethod
    def _validate_group_reminder_ttl(ttl_hours: int | None) -> None:
        if ttl_hours is not None and (
            isinstance(ttl_hours, bool)
            or not isinstance(ttl_hours, int)
            or not 1 <= ttl_hours <= 47
        ):
            raise ValueError("Срок жизни должен быть от 1 до 47 часов.")

    @staticmethod
    def _ensure_group_schedule_unique(
        connection: sqlite3.Connection,
        service_id: str,
        days: int,
        time: str,
        allow_duplicate: bool,
        *,
        excluding_id: int | None = None,
        enabled_only: bool = False,
        task: str | None = None,
        period: dict | None = None,
    ) -> None:
        # Напоминания разных задач в один слот не пересекаются (этап 3.1),
        # как и напоминания с непересекающимися периодами (этап 4.2).
        query = (
            "SELECT active_from, active_until FROM group_reminders "
            "WHERE service_id = ? "
            "AND reminder_days = ? AND reminder_time = ? AND task IS ?"
        )
        parameters: tuple = (service_id, days, time, task)
        if enabled_only:
            query += " AND enabled = 1"
        if excluding_id is not None:
            query += " AND id != ?"
            parameters += (excluding_id,)
        if not allow_duplicate and any(
            periods_overlap(dict(row), period or {})
            for row in connection.execute(query, parameters)
        ):
            raise ValueError(
                f"Напоминание за {days} дн. в {time} уже задано."
            )

    @staticmethod
    def _validate_personal_templates(
        templates: dict[str, str],
    ) -> None:
        if not isinstance(templates, dict) or any(
            not isinstance(task, str)
            or not isinstance(text, str)
            or not task.strip()
            or not text.strip()
            for task, text in templates.items()
        ):
            raise ValueError("Шаблоны личных сообщений должны быть непустыми")
        for task, template in templates.items():
            validate_notification_template(
                template,
                PERSONAL_TEMPLATE_FIELDS,
                f"Личный шаблон для задачи «{task}»",
            )

    def set_notification_settings(
        self,
        actor_id: int,
        service_id: str,
        *,
        reminder_days: int,
        reminder_time: str,
        group_template: str | None,
        personal_templates: dict[str, str],
        reminders: list[dict] | None = None,
        allow_duplicate_reminders: bool = False,
    ) -> None:
        """Deprecated compatibility wrapper; use the dedicated setters."""
        _validate_positive_id(actor_id, "actor_id")
        self._validate_group_reminder_values(
            reminder_days, reminder_time, None
        )
        if group_template is not None:
            if not isinstance(group_template, str) or not group_template.strip():
                raise ValueError("Текст группового уведомления не может быть пустым")
            validate_notification_template(
                group_template,
                GENERAL_GROUP_TEMPLATE_FIELDS,
                "Шаблон группового уведомления",
            )
        self._validate_personal_templates(personal_templates)
        normalized_reminders = (
            self._validate_reminders(
                reminders,
                allow_duplicates=allow_duplicate_reminders,
            )
            if reminders is not None
            else None
        )
        normalized_group_template = (
            group_template.strip() if group_template is not None else None
        )
        with self._connection() as connection:
            self._require_service(connection, service_id)
            self._require_service_editor(connection, actor_id, service_id)
            connection.execute(
                "UPDATE services SET reminder_days = ?, reminder_time = ?, "
                "group_template = ?, personal_templates_json = ? WHERE id = ?",
                (
                    reminder_days,
                    reminder_time,
                    normalized_group_template,
                    json.dumps(
                        personal_templates,
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    service_id,
                ),
            )
            self._audit(
                connection,
                actor_id,
                "service_default_template_updated",
                service_id,
                {"is_custom": normalized_group_template is not None},
            )
            self._audit(
                connection,
                actor_id,
                "service_personal_templates_updated",
                service_id,
                {"templates": personal_templates},
            )
            if normalized_reminders is None:
                primary = connection.execute(
                    "SELECT id FROM group_reminders WHERE service_id = ? "
                    "AND task IS NULL ORDER BY id LIMIT 1",
                    (service_id,),
                ).fetchone()
                if primary is None:
                    connection.execute(
                        "INSERT INTO group_reminders "
                        "(service_id, body, reminder_days, reminder_time) "
                        "VALUES (?, NULL, ?, ?)",
                        (service_id, reminder_days, reminder_time),
                    )
                else:
                    self._ensure_group_schedule_unique(
                        connection,
                        service_id,
                        reminder_days,
                        reminder_time,
                        allow_duplicate_reminders,
                        excluding_id=primary["id"],
                    )
                    connection.execute(
                        "UPDATE group_reminders SET reminder_days = ?, "
                        "reminder_time = ? WHERE id = ?",
                        (reminder_days, reminder_time, primary["id"]),
                    )
            else:
                self._replace_group_reminders(
                    connection,
                    service_id,
                    normalized_reminders,
                    allow_duplicate=allow_duplicate_reminders,
                )

    def _replace_group_reminders(
        self,
        connection: sqlite3.Connection,
        service_id: str,
        reminders: list[dict],
        *,
        allow_duplicate: bool,
    ) -> None:
        existing_rows = connection.execute(
            "SELECT id, reminder_days, reminder_time, task FROM group_reminders "
            "WHERE service_id = ?",
            (service_id,),
        ).fetchall()
        existing = {row["id"] for row in existing_rows}
        task_by_id = {row["id"]: row["task"] for row in existing_rows}
        final_ids = {
            item["id"] for item in reminders if item["id"] is not None
        }
        if final_ids - existing:
            raise ValueError("Одно из уведомлений устарело; обновите настройки.")
        if not allow_duplicate:
            seen = set()
            for item in reminders:
                key = (
                    item["reminder_days"],
                    item["reminder_time"],
                    task_by_id.get(item["id"]),
                )
                if key in seen:
                    raise ValueError(
                        f"Уведомление за {key[0]} дн. в {key[1]} уже задано."
                    )
                seen.add(key)
        removed = existing - final_ids
        if removed:
            placeholders = ",".join("?" for _ in removed)
            connection.execute(
                "DELETE FROM group_reminders WHERE service_id = ? "
                f"AND id IN ({placeholders})",
                (service_id, *sorted(removed)),
            )
        for reminder in reminders:
            if reminder["id"] is None:
                connection.execute(
                    "INSERT INTO group_reminders "
                    "(service_id, body, reminder_days, reminder_time) "
                    "VALUES (?, NULL, ?, ?)",
                    (
                        service_id,
                        reminder["reminder_days"],
                        reminder["reminder_time"],
                    ),
                )
                continue
            connection.execute(
                "UPDATE group_reminders SET reminder_days = ?, "
                "reminder_time = ? WHERE id = ?",
                (
                    reminder["reminder_days"],
                    reminder["reminder_time"],
                    reminder["id"],
                ),
            )

    def pending_max_group_reminders(self) -> list[dict]:
        self.flush_max_receipts()
        with self._connection(notify=False) as connection:
            return [dict(row) for row in connection.execute(
                "SELECT p.reminder_id, p.event_date, p.chat_id, p.run_date, p.ordinary_only, p.last_day, r.service_id "
                "FROM max_group_reminder_parts p JOIN group_reminders r ON r.id=p.reminder_id "
                "JOIN services s ON s.id=r.service_id JOIN max_group_chats c ON c.service_id=s.id AND c.chat_id=p.chat_id "
                "WHERE r.enabled=1 AND s.enabled=1 AND s.archived=0 AND p.run_date IS NOT NULL "
                "ORDER BY p.run_date, p.reminder_id, p.event_date",
            )]

    def max_group_reminder_pending(
        self, reminder_id: int, event_date: str, chat_id: int, *,
        generation: str | None = None, index: int | None = None,
    ) -> bool:
        with self._connection(notify=False) as connection:
            return connection.execute(
                "SELECT 1 FROM max_group_reminder_parts WHERE reminder_id=? AND event_date=? AND chat_id=? "
                "AND (? IS NULL OR (generation=? AND next_part=?))",
                (reminder_id, event_date, chat_id, generation, generation, index),
            ).fetchone() is not None

    def max_group_reminder_layout(self, reminder_id, event_date, chat_id) -> int:
        """0: original, 1: dated rows, 2: grouped; old rows retain their format."""
        with self._connection(notify=False) as connection:
            row = connection.execute(
                "SELECT contextual, layout_version FROM max_group_reminder_parts "
                "WHERE reminder_id=? AND event_date=? AND chat_id=?",
                (reminder_id, event_date, chat_id),
            ).fetchone()
            return 2 if row is None or row["layout_version"] == 2 else int(bool(row["contextual"]))

    def discard_max_group_reminder(self, reminder_id: int, event_date: str, chat_id: int) -> None:
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM max_group_reminder_parts WHERE reminder_id=? AND event_date=? AND chat_id=?",
                (reminder_id, event_date, chat_id),
            )

    def defer_max_group_reminder(
        self, reminder_id: int, event_date: str, chat_id: int, run_date: date,
        ordinary_only: bool, last_day: date, *, planned_at: datetime | None = None,
    ) -> None:
        """Schedule fresh rendering without replacing any acknowledged parts."""
        with self._connection() as connection:
            generation = secrets.token_hex(16)
            inserted = connection.execute(
                "INSERT OR IGNORE INTO max_group_reminder_parts "
                "(reminder_id,event_date,chat_id,parts_json,version,run_date,ordinary_only,last_day,contextual,generation,layout_version) "
                "SELECT r.id,?,c.chat_id,'[]','',?,?,?,1,?,2 FROM group_reminders r "
                "JOIN max_group_chats c ON c.service_id=r.service_id WHERE r.id=? AND c.chat_id=? AND r.enabled=1 "
                "AND NOT EXISTS (SELECT 1 FROM group_reminder_deliveries d WHERE d.reminder_id=r.id "
                "AND d.event_date=? AND d.recipient_key=?)",
                (event_date, run_date.isoformat(), ordinary_only, last_day.isoformat(),
                 generation, reminder_id, chat_id, event_date, f"max:{chat_id}"),
            )
            if inserted.rowcount:
                # The first part already exists as a job, even while rendering is deferred.
                self._enqueue_max_parts(connection, reminder_id, event_date, generation, 0, [None], planned_at=planned_at)

    @staticmethod
    def _enqueue_max_parts(connection, reminder_id, event_date, generation, first, parts, *, planned_at=None):
        from . import reminder_journal

        if first >= len(parts):
            return
        # A rule may change after the job is queued but before all parts are rendered.
        reminder = connection.execute(
            "SELECT service_id, ttl_hours AS ttl FROM reminder_journal WHERE delivery_key=?",
            (f"max:auto:{generation}:{first}",),
        ).fetchone()
        if reminder is None:
            reminder = connection.execute(
                "SELECT r.service_id, COALESCE(r.ttl_hours, s.group_reminder_ttl_hours) AS ttl "
                "FROM group_reminders r JOIN services s ON s.id=r.service_id WHERE r.id=?", (reminder_id,),
            ).fetchone()
        for index in range(first, len(parts)):
            delivery_id = reminder_journal.enqueue(
                connection, reminder["service_id"], reminder_id, event_date, "max", "auto", reminder["ttl"],
                key=f"max:auto:{generation}:{index}", planned_at=planned_at,
            )
            if parts[index] is not None:
                reminder_journal.set_body(connection, delivery_id, parts[index])

    def retry_max_group_reminder(self, reminder_id, event_date, chat_id, reason, *, generation=None):
        with self._connection(notify=False) as connection:
            row = connection.execute(
                "SELECT generation, next_part FROM max_group_reminder_parts "
                "WHERE reminder_id=? AND event_date=? AND chat_id=?", (reminder_id, event_date, chat_id),
            ).fetchone()
            if row and (generation is None or row["generation"] == generation):
                self._fail_max_parts(
                    connection, f"max:auto:{row['generation']}:{row['next_part']}", reason, retry=True,
                )

    def prepare_max_group_reminder(
        self, reminder_id: int, event_date: str, chat_id: int, parts: list[str], *,
        run_date: date, ordinary_only: bool, last_day: date | None = None, grouped_text: bool = False,
        cancellation: bool = False, planned_at: datetime | None = None,
    ) -> tuple[list[str], int, str | None]:
        """Keep acknowledged parts and refresh the pending text if the rendered schedule changed."""
        from .max_api import MAX_REMINDER_PART_UNITS, reminder_message_parts
        from .ui import escape_rich_text, visible_units

        correction_header = "Уточнение к напоминанию. Больше не актуально:\n"
        rendered = json.dumps(parts, ensure_ascii=False)
        version = hashlib.sha256(rendered.encode()).hexdigest()
        key = (reminder_id, event_date, chat_id)
        deadline = (last_day or date.fromisoformat(event_date)).isoformat()
        with self._connection() as connection:
            def queued(items, first, generation):
                self._enqueue_max_parts(
                    connection, reminder_id, event_date, generation, first, items, planned_at=planned_at,
                )
                return items, first, generation

            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT parts_json, next_part, version, removed_parts_json, last_day, generation "
                "FROM max_group_reminder_parts "
                "WHERE reminder_id=? AND event_date=? AND chat_id=?", key,
            ).fetchone()
            if row is None:
                if not parts:
                    return [], 0, None
                generation = secrets.token_hex(16)
                connection.execute(
                    "INSERT INTO max_group_reminder_parts (reminder_id, event_date, chat_id, "
                    "parts_json, version, run_date, ordinary_only, last_day, contextual, generation, layout_version) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                    (*key, rendered, version, run_date.isoformat(), ordinary_only, deadline, generation,
                     2 if grouped_text else 0),
                )
                return queued(parts, 0, generation)
            if not parts and row["next_part"] == 0:
                connection.execute(
                    "DELETE FROM max_group_reminder_parts WHERE reminder_id=? AND event_date=? AND chat_id=?", key,
                )
                return [], 0, None
            # A retry may render a new generation after the rule changed. Only
            # inherit the plan of this queue, never another send for the same date.
            previous = connection.execute(
                "SELECT planned_at FROM reminder_journal "
                "WHERE delivery_key GLOB ? AND planned_at IS NOT NULL LIMIT 1",
                (f"max:auto:{row['generation']}:*",),
            ).fetchone()
            if previous:
                planned_at = datetime.fromisoformat(previous["planned_at"])
            if row["last_day"] != deadline:
                connection.execute(
                    "UPDATE max_group_reminder_parts SET last_day=? "
                    "WHERE reminder_id=? AND event_date=? AND chat_id=?", (deadline, *key),
                )
            saved_parts = json.loads(row["parts_json"])
            next_part = row["next_part"]
            if row["version"] == version:
                return queued(saved_parts, next_part, row["generation"])

            # Keep the first journal entry reserved by defer_max_group_reminder.
            generation = secrets.token_hex(16) if row["version"] else row["generation"]
            if generation != row["generation"]:
                self._fail_max_parts(connection, f"max:auto:{row['generation']}:*", "superseded")
            if next_part == 0:
                connection.execute(
                    "UPDATE max_group_reminder_parts SET parts_json=?, version=?, removed_parts_json='[]', generation=? "
                    "WHERE reminder_id=? AND event_date=? AND chat_id=?", (rendered, version, generation, *key),
                )
                return queued(parts, 0, generation)

            saved_removals = json.loads(row["removed_parts_json"])
            if isinstance(saved_removals, list):
                # Снимки, созданные до сохранения исходных строк уточнения.
                saved_removals = {
                    str(index): saved_parts[index].removeprefix(correction_header).splitlines()
                    for index in saved_removals
                }
            retained = next_part
            if saved_removals.get(str(retained - 1)) == []:
                # Сначала закончим уточнение длинной строки, которое уже начали отправлять.
                while saved_removals.get(str(retained)) == []:
                    retained += 1
                if str(retained) in saved_removals:
                    retained += 1
            if grouped_text and cancellation and not parts:
                # A grouped correction replaces a whole snapshot, possibly over
                # several accepted parts. Do not subtract its headings/names as
                # if they were independent old assignments.
                combined = saved_parts[:next_part] + [
                    "Уточнение к напоминанию. Больше не актуально: ранее отправленные части этого напоминания отменены."
                ]
                connection.execute(
                    "UPDATE max_group_reminder_parts SET parts_json=?, version=?, removed_parts_json='{}', generation=? "
                    "WHERE reminder_id=? AND event_date=? AND chat_id=?",
                    (json.dumps(combined, ensure_ascii=False), version, generation, *key),
                )
                return queued(combined, next_part, generation)
            if grouped_text and parts:
                # Identical names under different headings have different meaning.
                # A line Counter cannot detect task/day swaps in a grouped message.
                # Keep the accepted cursor and publish a complete current version.
                updates = reminder_message_parts(
                    "Уточнение к напоминанию. Актуальный текст:\n\n" + "\n\n".join(parts)
                )
                combined = saved_parts[:retained] + updates
                removals = {index: lines for index, lines in saved_removals.items() if int(index) < retained}
                connection.execute(
                    "UPDATE max_group_reminder_parts SET parts_json=?, version=?, removed_parts_json=?, generation=? "
                    "WHERE reminder_id=? AND event_date=? AND chat_id=?",
                    (json.dumps(combined, ensure_ascii=False), version, json.dumps(removals), generation, *key),
                )
                return queued(combined, next_part, generation)
            confirmed = saved_parts[:retained]
            acknowledged: Counter[str] = Counter()
            acknowledged_order = []
            for index, part in enumerate(confirmed):
                if str(index) in saved_removals:
                    acknowledged.subtract(saved_removals[str(index)])
                else:
                    lines = [line for line in part.splitlines() if line.strip()]
                    acknowledged.update(lines)
                    acknowledged_order.extend(lines)
            desired_lines = [line for part in parts for line in part.splitlines() if line.strip()]
            desired = Counter(desired_lines)

            def unacknowledged_lines(lines, remaining, skipped):
                for line in lines:
                    if skipped[line] > 0:
                        skipped[line] -= 1
                    elif remaining[line] > 0:
                        remaining[line] -= 1
                        yield line

            removed = list(unacknowledged_lines(acknowledged_order, acknowledged - desired, desired.copy()))
            added = list(unacknowledged_lines(desired_lines, desired - acknowledged, +acknowledged))
            removal_parts = {
                index: lines for index, lines in saved_removals.items() if int(index) < retained
            }
            corrections = []
            short_lines = []
            short_units = 0

            def append_correction(text, lines):
                removal_parts[str(retained + len(corrections))] = lines
                corrections.append(correction_header + text)

            def flush_short_lines():
                nonlocal short_units
                if short_lines:
                    append_correction("\n".join(short_lines), short_lines.copy())
                    short_lines.clear()
                    short_units = 0

            rich_correction = any("\x00WEB:" in line for line in removed)
            for line in removed:
                units = visible_units(escape_rich_text(line) if rich_correction else line)
                if units <= MAX_REMINDER_PART_UNITS:
                    if short_units + 1 + units > MAX_REMINDER_PART_UNITS:
                        flush_short_lines()
                    short_units += units + bool(short_lines)
                    short_lines.append(line)
                    continue
                flush_short_lines()
                fragments = reminder_message_parts(line)
                for fragment in fragments[:-1]:
                    append_correction(fragment, [])
                append_correction(fragments[-1], [line])
            flush_short_lines()
            additions = reminder_message_parts("\n".join(added)) if added else []
            pending = saved_parts[next_part:retained] + corrections + additions
            if not pending:
                connection.execute(
                    "DELETE FROM max_group_reminder_parts WHERE reminder_id=? AND event_date=? AND chat_id=?", key,
                )
                if not cancellation:
                    connection.execute(
                        "INSERT OR IGNORE INTO group_reminder_deliveries "
                        "(reminder_id, event_date, recipient_key, delivered_at) VALUES (?, ?, ?, ?)",
                        (reminder_id, event_date, f"max:{chat_id}", _utc_now()),
                    )
                return [], 0, None
            parts = saved_parts[:next_part] + pending
            connection.execute(
                "UPDATE max_group_reminder_parts SET parts_json=?, version=?, removed_parts_json=?, generation=? "
                "WHERE reminder_id=? AND event_date=? AND chat_id=?",
                (json.dumps(parts, ensure_ascii=False), version, json.dumps(removal_parts), generation, *key),
            )
            return queued(parts, next_part, generation)

    def advance_max_group_reminder(
        self, reminder_id: int, event_date: str, chat_id: int, index: int, *,
        generation: str, complete: bool,
        cancellation: bool = False,
        mid: str | None = None, sent_at: datetime | None = None,
    ) -> bool:
        delivery_id = None
        with self._connection() as connection:
            if sent_at is not None or mid is not None:
                # Even a queue replaced during the POST can have an accepted message to delete.
                delivery_id = self._record_max_receipt(
                    connection, f"max:auto:{generation}:{index}", chat_id, mid, sent_at,
                )
            key = (reminder_id, event_date, chat_id, generation, index)
            match = "WHERE reminder_id=? AND event_date=? AND chat_id=? AND generation=? AND next_part=?"
            if complete:
                advanced = bool(connection.execute("DELETE FROM max_group_reminder_parts " + match, key).rowcount)
                if advanced and not cancellation:
                    connection.execute(
                        "INSERT OR IGNORE INTO group_reminder_deliveries "
                        "(reminder_id, event_date, recipient_key, delivered_at) VALUES (?, ?, ?, ?)",
                        (reminder_id, event_date, f"max:{chat_id}", _utc_now()),
                    )
            else:
                advanced = bool(connection.execute(
                    "UPDATE max_group_reminder_parts SET next_part=next_part+1 " + match, key,
                ).rowcount)
        if sent_at is not None or mid is not None:
            self.pending_group_max_receipts.pop((reminder_id, event_date, chat_id), None)
        self._finish_max_receipt(delivery_id)
        return advanced

    def is_group_reminder_delivered(
        self,
        reminder_id: int,
        event_date: str,
        recipient_key: str,
    ) -> bool:
        _validate_positive_id(reminder_id, "reminder_id")
        with self._connection() as connection:
            return connection.execute(
                "SELECT 1 FROM group_reminder_deliveries "
                "WHERE reminder_id = ? AND event_date = ? "
                "AND recipient_key = ?",
                (reminder_id, event_date, recipient_key),
            ).fetchone() is not None

    def _capture_telegram_receipts(self, connection, message_refs):
        # Keep the exact delivery ID with the independent deletion capture.
        # Multiple parts and repeated manual sends can share the same date.
        if not self.pending_telegram_receipts:
            return
        for delivery, (chat, mid, sent_at) in self.pending_telegram_receipts.items():
            if (chat, mid) not in message_refs:
                continue
            try:
                connection.execute(
                    """INSERT OR IGNORE INTO telegram_pending_receipts
                       (delivery_id,chat_id,message_id,sent_at) VALUES(?,?,?,?)""",
                    (delivery, chat, mid, sent_at.isoformat(timespec="seconds")),
                )
            except sqlite3.Error:
                # The deletion capture must still proceed if only this write failed.
                logging.getLogger(__name__).warning("Сохранение квитанции Telegram №%s отложено", delivery)

    def mark_group_reminder_delivered(
        self,
        reminder_id: int,
        event_date: str,
        recipient_key: str,
        *,
        message_refs: tuple[tuple[int, int], ...] = (),
        ttl_hours: int | None = None,
        sent_at: datetime | None = None,
        queue_range_report: bool = False,
    ) -> None:
        _validate_positive_id(reminder_id, "reminder_id")
        self._validate_group_reminder_ttl(ttl_hours)
        if ttl_hours is not None and message_refs:
            captured_at = sent_at or datetime.now(timezone.utc)
            if captured_at.tzinfo is None or captured_at.utcoffset() is None:
                raise ValueError("Время отправки должно содержать часовой пояс.")
            message_refs_json = json.dumps(message_refs, separators=(",", ":"))
        else:
            captured_at = None
            message_refs_json = None
        with self._connection() as connection:
            row = connection.execute(
                "SELECT service_id FROM group_reminders WHERE id = ?",
                (reminder_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Групповое напоминание не найдено.")
            if message_refs:
                self._capture_telegram_receipts(connection, message_refs)
            connection.execute(
                "INSERT OR IGNORE INTO group_reminder_deliveries "
                "(reminder_id, event_date, recipient_key, delivered_at) "
                "VALUES (?, ?, ?, ?)",
                (reminder_id, event_date, recipient_key, _utc_now()),
            )
            if queue_range_report:
                connection.execute(
                    "INSERT INTO pending_range_reports (service_id, source_sunday) "
                    "VALUES (?, ?) ON CONFLICT(service_id, source_sunday) DO UPDATE "
                    "SET generation = generation + 1",
                    (row["service_id"], event_date),
                )
            if message_refs_json is not None:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO group_reminder_expiry_captures (
                        service_id, reminder_id, event_date, message_refs_json,
                        ttl_hours, sent_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["service_id"],
                        reminder_id,
                        event_date,
                        message_refs_json,
                        ttl_hours,
                        captured_at.astimezone(timezone.utc).isoformat(
                            timespec="seconds"
                        ),
                    ),
                )

    def list_pending_range_reports(self) -> list[tuple[str, str]]:
        with self._connection() as connection:
            return [
                (row["service_id"], row["source_sunday"])
                for row in connection.execute(
                    "SELECT service_id, source_sunday FROM pending_range_reports"
                )
            ]

    def pending_range_report_generation(self, service_id: str, source_sunday: str) -> int | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT generation FROM pending_range_reports "
                "WHERE service_id = ? AND source_sunday = ?",
                (service_id, source_sunday),
            ).fetchone()
        return row["generation"] if row is not None else None

    def finish_pending_range_report(
        self, service_id: str, source_sunday: str, generation: int,
    ) -> None:
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM pending_range_reports "
                "WHERE service_id = ? AND source_sunday = ? AND generation = ?",
                (service_id, source_sunday, generation),
            )

    def record_group_reminder_messages(
        self,
        service_id: str,
        reminder_id: int,
        event_date: str,
        message_refs: tuple[tuple[int, int], ...],
        ttl_hours: int,
        *,
        sent_at: datetime | None = None,
    ) -> None:
        _validate_positive_id(reminder_id, "reminder_id")
        self._validate_group_reminder_ttl(ttl_hours)
        with self._connection() as connection:
            if connection.execute(
                "SELECT 1 FROM services WHERE id = ?", (service_id,)
            ).fetchone() is None:
                raise ValueError("Служение не найдено.")
            self._capture_telegram_receipts(connection, message_refs)
            self._insert_group_reminder_message_expirations(
                connection,
                service_id,
                reminder_id,
                event_date,
                message_refs,
                ttl_hours,
                sent_at or datetime.now(timezone.utc),
            )
            connection.execute(
                """
                DELETE FROM group_reminder_expiry_captures
                WHERE service_id = ? AND reminder_id = ? AND event_date = ?
                  AND message_refs_json = ?
                """,
                (
                    service_id,
                    reminder_id,
                    event_date,
                    json.dumps(message_refs, separators=(",", ":")),
                ),
            )

    def capture_group_reminder_messages(
        self,
        service_id: str,
        reminder_id: int,
        event_date: str,
        message_refs: tuple[tuple[int, int], ...],
        ttl_hours: int,
        *,
        sent_at: datetime | None = None,
    ) -> None:
        _validate_positive_id(reminder_id, "reminder_id")
        self._validate_group_reminder_ttl(ttl_hours)
        if not message_refs:
            raise ValueError("Нет Telegram-сообщений для планирования удаления.")
        captured_at = sent_at or datetime.now(timezone.utc)
        if captured_at.tzinfo is None or captured_at.utcoffset() is None:
            raise ValueError("Время отправки должно содержать часовой пояс.")
        refs_json = json.dumps(message_refs, separators=(",", ":"))
        with self._connection() as connection:
            if connection.execute(
                "SELECT 1 FROM services WHERE id = ?", (service_id,)
            ).fetchone() is None:
                raise ValueError("Служение не найдено.")
            self._capture_telegram_receipts(connection, message_refs)
            connection.execute(
                """
                INSERT OR IGNORE INTO group_reminder_expiry_captures (
                    service_id, reminder_id, event_date, message_refs_json,
                    ttl_hours, sent_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    service_id,
                    reminder_id,
                    event_date,
                    refs_json,
                    ttl_hours,
                    captured_at.astimezone(timezone.utc).isoformat(
                        timespec="seconds"
                    ),
                ),
            )

    def list_group_reminder_expiry_captures(self) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id, service_id, reminder_id, event_date,
                       message_refs_json, ttl_hours, sent_at
                FROM group_reminder_expiry_captures
                ORDER BY id
                """
            ).fetchall()
        return [
            {
                **dict(row),
                "message_refs": tuple(
                    (int(chat_id), int(message_id))
                    for chat_id, message_id in json.loads(
                        row["message_refs_json"]
                    )
                ),
                "sent_at": datetime.fromisoformat(row["sent_at"]),
            }
            for row in rows
        ]

    @staticmethod
    def _insert_group_reminder_message_expirations(
        connection: sqlite3.Connection,
        service_id: str,
        reminder_id: int,
        event_date: str,
        message_refs: tuple[tuple[int, int], ...],
        ttl_hours: int,
        sent_at: datetime,
    ) -> None:
        if not message_refs:
            raise ValueError("Нет Telegram-сообщений для планирования удаления.")
        if sent_at.tzinfo is None or sent_at.utcoffset() is None:
            raise ValueError("Время отправки должно содержать часовой пояс.")
        try:
            date.fromisoformat(event_date)
        except (TypeError, ValueError):
            raise ValueError("event_date должен быть датой YYYY-MM-DD.") from None
        delete_at = (
            sent_at.astimezone(timezone.utc) + timedelta(hours=ttl_hours)
        ).isoformat(timespec="seconds")
        for chat_id, message_id in message_refs:
            if (
                isinstance(chat_id, bool)
                or not isinstance(chat_id, int)
                or chat_id >= 0
                or isinstance(message_id, bool)
                or not isinstance(message_id, int)
                or message_id <= 0
            ):
                raise ValueError("Некорректный ID группового сообщения.")
            # A delayed multipart capture can outlive an already completed
            # expiry. Do not schedule that part again or lose its final state.
            if connection.execute("""
                SELECT 1 FROM reminder_journal
                WHERE channel='telegram' AND status IN ('deleted','missing','delete_failed')
                  AND id IN (
                    SELECT id FROM reminder_journal WHERE channel='telegram' AND chat_id=? AND message_id=?
                    UNION ALL
                    SELECT delivery_id FROM telegram_pending_receipts WHERE chat_id=? AND message_id=?
                  )
            """, (chat_id, str(message_id), chat_id, message_id)).fetchone():
                continue
            connection.execute(
                """
                INSERT OR IGNORE INTO group_reminder_message_expirations (
                    service_id, reminder_id, event_date, chat_id, message_id,
                    delete_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    service_id,
                    reminder_id,
                    event_date,
                    chat_id,
                    message_id,
                    delete_at,
                ),
            )
            from . import reminder_journal
            reminder_journal.attach_telegram(connection, connection.execute(
                "SELECT * FROM group_reminder_message_expirations WHERE chat_id=? AND message_id=?",
                (chat_id, message_id),
            ).fetchone())

    def list_due_group_reminder_messages(
        self, now: datetime, *, limit: int = 100
    ) -> list[dict]:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Время проверки должно содержать часовой пояс.")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit должен быть положительным целым числом.")
        now_text = now.astimezone(timezone.utc).isoformat(timespec="seconds")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id, service_id, reminder_id, event_date, chat_id,
                       message_id, delete_at, attempts
                FROM group_reminder_message_expirations
                WHERE failed_at IS NULL AND delete_at <= ?
                  AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                ORDER BY attempts, delete_at, id
                LIMIT ?
                """,
                (now_text, now_text, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def complete_group_reminder_message_deletion(self, expiration_id: int, *, missing=False) -> None:
        _validate_positive_id(expiration_id, "expiration_id")
        with self._connection(notify=False) as connection:
            from . import reminder_journal
            reminder_journal.telegram_result(connection, expiration_id, "missing" if missing else "deleted")
            connection.execute(
                "DELETE FROM group_reminder_message_expirations WHERE id = ?",
                (expiration_id,),
            )

    def record_group_reminder_message_delete_error(
        self,
        expiration_id: int,
        error: str,
        now: datetime,
        *,
        retry_after: int | None = None,
        final: bool = False,
        warning: str | None = None,
    ) -> None:
        _validate_positive_id(expiration_id, "expiration_id")
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Время ошибки должно содержать часовой пояс.")
        now_utc = now.astimezone(timezone.utc)
        with self._connection(notify=False) as connection:
            row = connection.execute(
                "SELECT attempts FROM group_reminder_message_expirations "
                "WHERE id = ?",
                (expiration_id,),
            ).fetchone()
            if row is None:
                return
            attempts = row["attempts"] + 1
            next_attempt = None
            failed_at = None
            if final:
                failed_at = now_utc.isoformat(timespec="seconds")
            else:
                delay = retry_after or min(60, 2 ** min(attempts, 6))
                next_attempt = (
                    now_utc + timedelta(seconds=delay)
                ).isoformat(timespec="seconds")
            from . import reminder_journal
            reminder_journal.telegram_result(
                connection, expiration_id, "delete_failed" if final else "delete_retry",
                reason="rejected" if final else ("rate_limit" if retry_after else "unconfirmed"),
                retry_at=next_attempt, now=now,
            )
            connection.execute(
                """
                UPDATE group_reminder_message_expirations
                SET attempts = ?, next_attempt_at = ?, failed_at = ?,
                    last_error = ?
                WHERE id = ?
                """,
                (attempts, next_attempt, failed_at, error[:500], expiration_id),
            )
            if final and warning is not None:
                connection.execute(
                    "INSERT OR IGNORE INTO group_reminder_expiry_warnings "
                    "(expiration_id, message) VALUES (?, ?)",
                    (expiration_id, warning),
                )

    def list_group_reminder_expiry_warnings(self) -> list[dict]:
        with self._connection(notify=False) as connection:
            rows = connection.execute(
                "SELECT expiration_id, message FROM group_reminder_expiry_warnings "
                "ORDER BY expiration_id LIMIT 100"
            ).fetchall()
        return [dict(row) for row in rows]

    def complete_group_reminder_expiry_warning(self, expiration_id: int) -> None:
        _validate_positive_id(expiration_id, "expiration_id")
        with self._connection(notify=False) as connection:
            connection.execute(
                "DELETE FROM group_reminder_expiry_warnings WHERE expiration_id = ?",
                (expiration_id,),
            )

    # Deprecated aliases retained for older integrations.
    def is_service_reminder_delivered(
        self,
        service_id: str,
        reminder_id: int,
        event_date: str,
        recipient_key: str,
    ) -> bool:
        reminder = self._resolve_group_reminder_id(service_id, reminder_id)
        return bool(
            reminder
            and self.is_group_reminder_delivered(
                reminder["id"], event_date, recipient_key
            )
        )

    def mark_service_reminder_delivered(
        self,
        service_id: str,
        reminder_id: int,
        event_date: str,
        recipient_key: str,
    ) -> None:
        reminder = self._resolve_group_reminder_id(service_id, reminder_id)
        if reminder is None:
            raise ValueError("Групповое напоминание не найдено.")
        self.mark_group_reminder_delivered(
            reminder["id"], event_date, recipient_key
        )

    def _resolve_group_reminder_id(
        self, service_id: str, reminder_id: int
    ) -> dict | None:
        _validate_positive_id(reminder_id, "reminder_id")
        with self._connection() as connection:
            legacy_mapping = connection.execute(
                "SELECT reminders.id, reminders.service_id, reminders.body, "
                "reminders.reminder_days, reminders.reminder_time, "
                "reminders.enabled, reminders.created_at "
                "FROM group_reminder_legacy_ids AS legacy "
                "JOIN group_reminders AS reminders "
                "ON reminders.id = legacy.reminder_id "
                "WHERE legacy.legacy_id = ? AND reminders.service_id = ?",
                (reminder_id, service_id),
            ).fetchone()
            if legacy_mapping is not None:
                return {
                    **dict(legacy_mapping),
                    "enabled": bool(legacy_mapping["enabled"]),
                }
            current = connection.execute(
                "SELECT id, service_id, body, reminder_days, reminder_time, "
                "enabled, created_at, task, active_from, active_until "
                "FROM group_reminders "
                "WHERE id = ? AND service_id = ?",
                (reminder_id, service_id),
            ).fetchone()
        return (
            {**dict(current), "enabled": bool(current["enabled"])}
            if current is not None
            else None
        )

    @staticmethod
    def _validate_reminders(
        reminders: list[dict], *, allow_duplicates: bool = False
    ) -> list[dict]:
        if not isinstance(reminders, list):
            raise ValueError("Настройки уведомлений имеют неверный формат.")
        normalized = []
        seen: set[tuple[int, str]] = set()
        seen_ids: set[int] = set()
        for reminder in reminders:
            if not isinstance(reminder, dict):
                raise ValueError("Настройка уведомления имеет неверный формат.")
            days = reminder.get("reminder_days")
            reminder_time = reminder.get("reminder_time")
            if isinstance(days, bool) or not isinstance(days, int) or days < 0:
                raise ValueError("Число дней должно быть целым числом от 0 до 6.")
            if days > 6:
                raise ValueError("Число дней должно быть целым числом от 0 до 6.")
            if not isinstance(reminder_time, str) or not re.fullmatch(
                r"(?:[01]\d|2[0-3]):[0-5]\d", reminder_time
            ):
                raise ValueError("Время уведомления должно быть в формате HH:MM.")
            key = (days, reminder_time)
            if key in seen and not allow_duplicates:
                raise ValueError(
                    f"Уведомление за {days} дн. в {reminder_time} уже задано."
                )
            seen.add(key)
            reminder_id = reminder.get("id")
            if reminder_id is not None and (
                isinstance(reminder_id, bool)
                or not isinstance(reminder_id, int)
                or reminder_id <= 0
            ):
                raise ValueError("Идентификатор уведомления некорректен.")
            if reminder_id is not None and reminder_id in seen_ids:
                raise ValueError("Идентификатор уведомления указан повторно.")
            if reminder_id is not None:
                seen_ids.add(reminder_id)
            normalized.append(
                {
                    "id": reminder_id,
                    "reminder_days": days,
                    "reminder_time": reminder_time,
                }
            )
        return normalized

    @staticmethod
    def _replace_service_reminders(
        connection: sqlite3.Connection,
        service_id: str,
        reminders: list[dict],
    ) -> None:
        """Deprecated compatibility helper operating on the new table."""
        existing_rows = connection.execute(
            "SELECT id, reminder_days, reminder_time "
            "FROM group_reminders WHERE service_id = ?",
            (service_id,),
        ).fetchall()
        existing = {row["id"] for row in existing_rows}
        requested_ids = {
            reminder["id"]
            for reminder in reminders
            if reminder["id"] is not None
        }
        if requested_ids - existing:
            raise ValueError("Одно из уведомлений устарело; обновите настройки.")
        final_reminders = []
        for reminder in reminders:
            if reminder["id"] is None:
                cursor = connection.execute(
                    "INSERT INTO group_reminders "
                    "(service_id, body, reminder_days, reminder_time) "
                    "VALUES (?, NULL, ?, ?)",
                    (
                        service_id,
                        reminder["reminder_days"],
                        reminder["reminder_time"],
                    ),
                )
                final_reminders.append({**reminder, "id": cursor.lastrowid})
            else:
                final_reminders.append(reminder)

        final_by_id = {
            reminder["id"]: reminder for reminder in final_reminders
        }
        final_ids = set(final_by_id)
        existing_by_id = {row["id"]: row for row in existing_rows}
        changed_ids = set()
        for existing_row in existing_rows:
            reminder_id = existing_row["id"]
            final = final_by_id.get(reminder_id)
            old_schedule = (
                existing_row["reminder_days"],
                existing_row["reminder_time"],
            )
            unchanged = final is not None and (
                final["reminder_days"], final["reminder_time"]
            ) == old_schedule
            if unchanged:
                continue

            changed_ids.add(reminder_id)

        if changed_ids:
            placeholders = ",".join("?" for _ in changed_ids)
            original_deliveries = connection.execute(
                "SELECT reminder_id, event_date, recipient_key, delivered_at "
                "FROM group_reminder_deliveries "
                "WHERE reminder_id IN "
                f"({placeholders})",
                tuple(sorted(changed_ids)),
            ).fetchall()
            deliveries_by_source = {}
            for delivery in original_deliveries:
                deliveries_by_source.setdefault(
                    delivery["reminder_id"], []
                ).append(delivery)

            # Remove all changing histories before copying the original rows,
            # so a two-way schedule swap cannot consume rows copied earlier.
            connection.execute(
                "DELETE FROM group_reminder_deliveries "
                "WHERE reminder_id IN "
                f"({placeholders})",
                tuple(sorted(changed_ids)),
            )
            for reminder_id in changed_ids:
                old_row = existing_by_id[reminder_id]
                old_schedule = (
                    old_row["reminder_days"],
                    old_row["reminder_time"],
                )
                survivors = [
                    reminder
                    for reminder in final_reminders
                    if (
                        reminder["reminder_days"],
                        reminder["reminder_time"],
                    ) == old_schedule
                ]
                for survivor in survivors:
                    for delivery in deliveries_by_source.get(reminder_id, ()):
                        connection.execute(
                            """
                            INSERT OR IGNORE INTO group_reminder_deliveries (
                                reminder_id, event_date, recipient_key,
                                delivered_at
                            ) VALUES (?, ?, ?, ?)
                            """,
                            (
                                survivor["id"],
                                delivery["event_date"],
                                delivery["recipient_key"],
                                delivery["delivered_at"],
                            ),
                        )

        for reminder in final_reminders:
            existing_row = existing_by_id.get(reminder["id"])
            if existing_row is None:
                continue
            if (
                existing_row["reminder_days"] != reminder["reminder_days"]
                or existing_row["reminder_time"] != reminder["reminder_time"]
            ):
                connection.execute(
                    "UPDATE group_reminders "
                    "SET reminder_days = ?, reminder_time = ? "
                    "WHERE service_id = ? AND id = ?",
                    (
                        reminder["reminder_days"],
                        reminder["reminder_time"],
                        service_id,
                        reminder["id"],
                    ),
                )
        removed_ids = existing - final_ids
        if removed_ids:
            placeholders = ",".join("?" for _ in removed_ids)
            connection.execute(
                "DELETE FROM group_reminders WHERE service_id = ? "
                f"AND id IN ({placeholders})",
                (service_id, *sorted(removed_ids)),
            )

    def _check_binding_pairs(self, connection, service_id: str, telegram_id: int) -> None:
        # Inspect the resulting aliases in the binding transaction. Moving a
        # name away from a legacy conflict must remain possible.
        if member_key_migration.installed(connection):
            pairs = connection.execute(
                "SELECT DISTINCT p.peer_service_id,p.peer_membership_id FROM member_together p "
                "JOIN service_members m USING(service_id,membership_id) "
                "WHERE m.service_id=? AND m.telegram_id=? LIMIT 2", (service_id, telegram_id),
            ).fetchall()
            if len(pairs) > 1:
                raise ValueError("У записей одного Telegram-аккаунта настроены разные пары. "
                                 "Сначала проверьте привязки Telegram этих записей в составе.")
            return
        peers = {
            (row["peer_service_id"], self._member_aliases(
                connection, row["peer_service_id"], row["peer_name"],
            )[0])
            for row in connection.execute(
                "SELECT p.peer_service_id, p.peer_name FROM member_together p "
                "JOIN service_members m ON m.service_id=p.service_id AND m.name=p.name "
                "WHERE m.service_id=? AND m.telegram_id=?", (service_id, telegram_id),
            )
        }
        if len(peers) > 1:
            raise ValueError(
                "У записей одного Telegram-аккаунта настроены разные пары. "
                "Сначала проверьте привязки Telegram этих записей в составе."
            )

    @staticmethod
    def _require_unambiguous_contact(connection, service, name, *, legacy_roster=False):
        """Guard legacy writes until their callers provide a membership ID."""
        owners = connection.execute(
            "SELECT telegram_id FROM responsible_contacts WHERE service_id=? AND name=? "
            "UNION SELECT telegram_id FROM service_members WHERE service_id=? AND name=? "
            "AND (telegram_id IS NOT NULL OR ?) LIMIT 2",
            (service, name, service, name, ServiceRegistry._has_identity_projection(connection)),
        ).fetchall()
        if len(owners) > 1 and legacy_roster and not ServiceRegistry._has_identity_projection(connection):
            # Before catalog activation a roster edit refers to the single
            # roster row. Never extend the edit to a contact-only namesake.
            roster = connection.execute(
                "SELECT telegram_id FROM service_members WHERE service_id=? AND name=?",
                (service, name),
            ).fetchone()
            if roster and roster[0]:
                return roster[0]
        if len(owners) > 1:
            raise ValueError("Уточните участника. У нескольких аккаунтов совпадает имя.")
        return owners[0][0] if owners else None

    def set_responsible_contact(
        self,
        actor_id: int,
        service_id: str,
        task: str,
        name: str,
        telegram_id: int,
        username: str = "",
        *,
        from_username: bool = False,
        expected_membership=...,
        expected_issues=None,
        from_assignment: bool = False,
    ) -> None:
        """Привязывает Telegram к имени в задаче и ко всем задачам этого имени.

        Привязка — к человеку: прежний Telegram ID этого имени в других
        задачах заменяется, чтобы у человека не осталось двух ID.
        """
        _validate_positive_id(actor_id, "actor_id")
        _validate_positive_id(telegram_id, "telegram_id")
        task = task.strip()
        name = name.strip()
        if not task or not name:
            raise ValueError("Название задачи и имя ответственного обязательны")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service_editor(connection, actor_id, service_id)
            if not from_username:
                registry_relations.check_card(connection, service_id, name, expected_membership)
            if from_username:
                delivery_key_migration.require_owner(connection, service_id, name, expected_membership)
                delivery_key_migration.require_binding_issues(connection, service_id, [task], expected_issues)
            previous_account = self._require_unambiguous_contact(
                connection, service_id, name, legacy_roster=True,
            )
            if from_username or (from_assignment and connection.projected):
                self._prepare_contact_assignment(
                    connection, actor_id, service_id, name, telegram_id,
                    allow_return=from_assignment and not from_username,
                )
            self._require_service(connection, service_id)
            other_tasks = [
                row["task"]
                for row in connection.execute(
                    "SELECT DISTINCT task FROM responsible_contacts "
                    "WHERE service_id = ? AND name = ? AND task != ? AND telegram_id=?",
                    (service_id, name, task, previous_account),
                )
            ]
            connection.execute(
                """
                INSERT INTO service_members (
                    rowid, service_id, name, telegram_id, username, source,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, 'manual', ?)
                ON CONFLICT(rowid) DO UPDATE SET
                    telegram_id = excluded.telegram_id,
                    username = excluded.username,
                    updated_at = excluded.updated_at
                """,
                (
                    member_key_migration.roster_row(connection, service_id, name),
                    service_id, name, telegram_id,
                    username.strip().lstrip("@"), _utc_now(),
                ),
            )
            self._check_binding_pairs(connection, service_id, telegram_id)
            for contact_task in (task, *other_tasks):
                self._write_contact(
                    connection, actor_id, service_id, contact_task, name,
                    telegram_id, username.strip().lstrip("@"), previous_account=previous_account,
                )
            self._clear_member_exclusion(connection, service_id, name)
            self._retain_manual_members(connection, service_id, name)
            self._drop_username_binding(connection, service_id, name)
            self._cleanup_unbound_user_data(connection, service_id)
            self._audit(
                connection, actor_id, "responsible_contact_updated", service_id,
                {"task": task, "name": name, "telegram_id": telegram_id},
            )

    @staticmethod
    def _write_contact(
        connection: sqlite3.Connection,
        actor_id: int,
        service_id: str,
        task: str,
        name: str,
        telegram_id: int,
        username: str,
        *,
        previous_account: int | None = None,
    ) -> None:
        locator = delivery_key_migration.contact_row(
            connection, service_id, task, name, telegram_id, previous_account,
        )
        if previous_account is not None and previous_account != telegram_id:
            connection.execute(
                "DELETE FROM responsible_contacts WHERE service_id=? AND task=? AND telegram_id=? AND name=?",
                (service_id, task, previous_account, name),
            )
        connection.execute(
            """
            INSERT INTO responsible_contacts (rowid,
                service_id, task, name, telegram_id, username,
                updated_by, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(rowid) DO UPDATE SET
                name=excluded.name, username=excluded.username,
                updated_by=excluded.updated_by, updated_at=excluded.updated_at
            """,
            (
                locator,
                service_id, task, name, telegram_id, username, actor_id,
                _utc_now(),
            ),
        )

    @staticmethod
    def _cleanup_unbound_user_data(
        connection: sqlite3.Connection, service_id: str
    ) -> None:
        """Удаляет личные настройки задач, к которым пользователь не привязан."""
        connection.execute(
            """
            DELETE FROM user_notification_prefs
            WHERE service_id = ? AND NOT EXISTS (
                SELECT 1 FROM responsible_contacts
                WHERE responsible_contacts.service_id = ?
                  AND responsible_contacts.telegram_id =
                          user_notification_prefs.actor_id
            )
            """,
            (service_id, service_id),
        )
        connection.execute(
            """
            DELETE FROM user_reminder_texts
            WHERE service_id = ? AND NOT EXISTS (
                SELECT 1 FROM responsible_contacts
                WHERE responsible_contacts.service_id =
                          user_reminder_texts.service_id
                  AND responsible_contacts.task = user_reminder_texts.task
                  AND responsible_contacts.telegram_id =
                          user_reminder_texts.actor_id
            )
            """,
            (service_id,),
        )

    def member_task_revision(self, service_id):
        with self._connection() as db:
            return registry_relations.task_revision(db, service_id)

    def member_card_owners(self, service_id):
        """Freeze membership IDs when presenting the Telegram selection list."""
        with self._connection() as db:
            if not member_key_migration.installed(db):
                return None
            return {name: mid for name, mid in db.execute(
                "SELECT json_extract(source_json,'$.name') AS label, MIN(membership_id) "
                "FROM identity_sources WHERE service_id=? AND retired_at IS NULL "
                "AND source_table IN ('service_members','responsible_contacts') AND membership_id IS NOT NULL "
                "GROUP BY label HAVING COUNT(DISTINCT membership_id)=1", (service_id,),
            )}

    def member_card_owner(self, service_id, name, expected=...):
        with self._connection() as db:
            db.execute("BEGIN")
            if not member_key_migration.installed(db):
                return ...
            registry_relations.check_card(db, service_id, name, expected)
            return delivery_key_migration.binding_owner(db, service_id, name)

    def list_service_members(self, service_id: str) -> list[dict]:
        """Состав служения: сначала люди из «Списков», затем остальные."""
        with self._connection() as connection:
            self._require_service(connection, service_id)
            rows = connection.execute(
                "SELECT name, telegram_id, username, tasks_json, in_list, "
                "source, tasks_manual, day_offset, month_min, month_max, "
                "week_tasks_json FROM service_members "
                "WHERE service_id = ? ORDER BY in_list DESC, rowid",
                (service_id,),
            ).fetchall()
        return [
            {
                "name": row["name"],
                "telegram_id": row["telegram_id"],
                "username": row["username"],
                "tasks": sort_tasks_for_display(
                    json.loads(row["tasks_json"]), service_id,
                ),
                "in_list": bool(row["in_list"]),
                "source": row["source"],
                "tasks_manual": bool(row["tasks_manual"]),
                "day_offset": row["day_offset"],
                "month_limit": _member_limit(row),
                "week_tasks": (
                    sort_tasks_for_display(_week_tasks(row), service_id)
                    if _week_tasks(row) is not None else None
                ),
            }
            for row in rows
        ]

    @staticmethod
    def _retain_manual_members(
        connection: sqlite3.Connection, service_id: str | None = None, name: str | None = None,
    ) -> None:
        """Сохраняем вне «Списков» привязанных участников с ручными задачами.

        Без Telegram нельзя отличить возврат тёзки. Смена источника проходит
        через обычную синхронизацию участия и не меняет отметку Excel.
        """
        connection.execute(
            """
            UPDATE service_members AS m SET source = 'manual'
            WHERE m.source = 'excel' AND m.in_list = 0 AND m.tasks_manual = 1
              AND typeof(m.telegram_id) = 'integer' AND m.telegram_id > 0
              AND (:service IS NULL OR m.service_id = :service)
              AND (:name IS NULL OR m.name = :name)
              AND json_array_length(CASE WHEN json_valid(m.tasks_json) THEN m.tasks_json END) > 0
              AND NOT EXISTS (
                  SELECT 1 FROM service_member_exclusions e
                  WHERE e.service_id = m.service_id AND e.name = m.name
              )
            """,
            {"service": service_id, "name": name},
        )

    def sync_service_rosters(self, rosters) -> None:
        """Переносит состав служений с листа «Списки» (системная операция).

        rosters — {service_id: [RosterMember]}. Из файла берутся только
        имена и задачи; Telegram ID и username задаются только в боте. Люди,
        которых больше нет в «Списках», остаются с отметкой «нет в списке».
        Убранные из состава в боте не возвращаются.
        """
        now = _utc_now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            active = {
                row["id"]
                for row in connection.execute(
                    "SELECT id FROM services WHERE archived = 0"
                )
            }
            for service_id, members in rosters.items():
                if service_id not in active:
                    continue
                if service_id == "office_cleaning":
                    office_tasks = connection.execute(
                        "SELECT name FROM service_tasks WHERE service_id=?", (service_id,),
                    ).fetchall()
                    if len(office_tasks) == 1:
                        members = [
                            replace(member, tasks=(office_tasks[0]["name"],))
                            if not member.tasks else member for member in members
                        ]
                excluded = {
                    row["name"]
                    for row in connection.execute(
                        "SELECT name FROM service_member_exclusions "
                        "WHERE service_id = ?",
                        (service_id,),
                    )
                }
                members = [
                    member for member in members if member.name not in excluded
                ]
                names = [member.name for member in members]
                # The parser combines one person's tasks before this call.
                # A second row with the same key would overwrite the first.
                if len(names) != len(set(names)):
                    raise ValueError("Повтор участника в составе. Уточните записи перед импортом.")
                placeholders = ", ".join("?" for _ in names) or "''"
                if names and member_key_migration.installed(connection):
                    # An unverified return creates a new catalog owner. The old
                    # member's personal overrides belong to the closed period.
                    connection.execute(
                        "UPDATE service_members SET day_offset=NULL,month_min=NULL,month_max=NULL,"
                        "week_tasks_json=NULL,tasks_manual=0 WHERE service_id=? AND source='excel' "
                        f"AND in_list=0 AND telegram_id IS NULL AND name IN ({placeholders}) "
                        "AND (tasks_manual!=0 OR day_offset IS NOT NULL OR month_min IS NOT NULL "
                        "OR month_max IS NOT NULL OR week_tasks_json IS NOT NULL)",
                        (service_id, *names),
                    )
                for member in members:
                    connection.execute(
                        """
                        INSERT INTO service_members (
                            rowid, service_id, name, tasks_json, in_list, source,
                            updated_at
                        ) VALUES (?, ?, ?, ?, 1, 'excel', ?)
                        ON CONFLICT(rowid) DO UPDATE SET
                            tasks_json = CASE
                                WHEN service_members.tasks_manual = 1
                                THEN service_members.tasks_json
                                ELSE excluded.tasks_json END,
                            in_list = 1
                        -- Без изменений строка не пишется: запись считается
                        -- изменением данных (бэкап, обновление задач).
                        -- Задачи, заданные в боте, файл не меняет.
                        WHERE (service_members.tasks_manual = 0
                               AND service_members.tasks_json
                                   IS NOT excluded.tasks_json)
                           OR service_members.in_list = 0
                        """,
                        (
                            member_key_migration.roster_row(connection, service_id, member.name),
                            service_id,
                            member.name,
                            json.dumps(list(member.tasks), ensure_ascii=False),
                            now,
                        ),
                    )
                connection.execute(
                    "UPDATE service_members SET in_list = 0 "
                    "WHERE service_id = ? AND in_list = 1 "
                    f"AND name NOT IN ({placeholders})",
                    (service_id, *names),
                )
                self._retain_manual_members(connection, service_id)
                manual = {
                    row["name"]
                    for row in connection.execute(
                        "SELECT name FROM service_members WHERE service_id = ? "
                        "AND tasks_manual = 1",
                        (service_id,),
                    )
                }
                for member in members:
                    if member.name in manual:
                        continue
                    self._ensure_member_task_contacts(
                        connection, service_id, member.name, member.tasks
                    )

    def bind_service_member(
        self,
        actor_id: int,
        service_id: str,
        name: str,
        telegram_id: int,
        username: str = "",
        tasks=(),
        *,
        from_readiness: bool = False,
        connection: sqlite3.Connection | None = None,
        from_username: bool = False,
        expected_membership=...,
        expected_issues=None,
        from_assignment: bool = False,
    ) -> None:
        """Привязывает Telegram к человеку служения во всех его задачах.

        from_readiness — «➕ В состав» из опроса готовности и «➕ Другой
        человек из Telegram»: имя, уже занятое другим Telegram ID, не
        перезаписывается.

        Задачи — из «Списков», из прежних привязок этого имени и tasks
        (например, задачи из графика). Человек не из состава добавляется.
        """
        _validate_positive_id(actor_id, "actor_id")
        _validate_positive_id(telegram_id, "telegram_id")
        # Имя как в графике и «Списках» (без схлопывания пробелов), иначе
        # привязка не совпала бы с записью графика.
        name = name.strip() if isinstance(name, str) else ""
        if not name or "\x00" in name:
            raise ValueError("Имя участника обязательно.")
        username = username.strip().lstrip("@")
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            if not connection.in_transaction:
                connection.execute("BEGIN IMMEDIATE")
            # Админ служения — как и супер-администратор (кроме назначения
            # админов, всё по своему служению).
            self._require_service_editor(connection, actor_id, service_id)
            if not from_username:
                registry_relations.check_card(connection, service_id, name, expected_membership)
            if from_username:
                delivery_key_migration.require_owner(connection, service_id, name, expected_membership)
                tasks = tuple(tasks)
                if tasks or expected_membership is not ...:
                    delivery_key_migration.require_binding_issues(connection, service_id, tasks, expected_issues)
            previous_account = self._require_unambiguous_contact(
                connection, service_id, name, legacy_roster=True,
            )
            # A poll answer or a shared user in the schedule editor may predate
            # an account change, just like a pending contact selection.
            if from_username or ((from_assignment or from_readiness) and connection.projected):
                self._prepare_contact_assignment(
                    connection, actor_id, service_id, name, telegram_id,
                    allow_return=from_assignment and not (from_username or from_readiness),
                )
            self._require_service(connection, service_id)
            roster_row = member_key_migration.roster_row(connection, service_id, name)
            member = connection.execute(
                "SELECT tasks_json, telegram_id, tasks_manual "
                "FROM service_members WHERE rowid = ?",
                (roster_row,),
            ).fetchone()
            # Имя уже у другого Telegram — в составе или в привязках
            # «👥 Команда»: чужие привязки не перезаписываются.
            if from_readiness and (
                (member is not None and member["telegram_id"] not in (
                    None, telegram_id,
                ))
                or connection.execute(
                    "SELECT 1 FROM responsible_contacts WHERE service_id = ? "
                    "AND name = ? AND telegram_id != ?",
                    (service_id, name, telegram_id),
                ).fetchone() is not None
            ):
                raise ValueError(
                    f"«{name}» в составе уже привязан к другому Telegram — "
                    "добавьте через «👥 Команда»."
                )
            now = _utc_now()
            if member is None:
                connection.execute(
                    "INSERT INTO service_members (service_id, name, "
                    "telegram_id, username, source, updated_at) "
                    "VALUES (?, ?, ?, ?, 'manual', ?)",
                    (service_id, name, telegram_id, username, now),
                )
                self._clear_member_exclusion(connection, service_id, name)
                roster_tasks = []
            else:
                # «➕ В состав» возвращает выпавшего из «Списков»: он снова
                # в составе — как добавленный в боте.
                connection.execute(
                    "UPDATE service_members SET telegram_id = ?, "
                    "username = ?, updated_at = ?, source = CASE "
                    "WHEN ? AND in_list = 0 THEN 'manual' ELSE source END "
                    "WHERE rowid = ?",
                    (telegram_id, username, now, int(from_readiness), roster_row),
                )
                self._retain_manual_members(connection, service_id, name)
                roster_tasks = json.loads(member["tasks_json"])
            self._check_binding_pairs(connection, service_id, telegram_id)
            bound_tasks = [
                row["task"]
                for row in connection.execute(
                    "SELECT DISTINCT task FROM responsible_contacts "
                    "WHERE service_id = ? AND name = ? AND telegram_id=?",
                    (service_id, name, previous_account),
                )
            ]
            all_tasks = list(dict.fromkeys([*roster_tasks, *bound_tasks, *tasks]))
            if member is not None and member["tasks_manual"]:
                # Задачи заданы в боте — привязка только к ним (снятые
                # вручную не возвращаются из графика).
                all_tasks = roster_tasks
                placeholders = ", ".join("?" for _ in all_tasks) or "''"
                connection.execute(
                    "DELETE FROM responsible_contacts WHERE service_id = ? "
                    "AND name = ? AND telegram_id = ? "
                    f"AND task NOT IN ({placeholders})",
                    (service_id, name, telegram_id, *all_tasks),
                )
            for task in all_tasks:
                self._write_contact(
                    connection, actor_id, service_id, task, name,
                    telegram_id, username, previous_account=previous_account,
                )
            self._drop_username_binding(connection, service_id, name)
            self._cleanup_unbound_user_data(connection, service_id)
            self._audit(
                connection, actor_id, "service_member_bound", service_id,
                {"name": name, "telegram_id": telegram_id, "tasks": all_tasks},
            )

    @contextmanager
    def _member_edit(self, connection, *, immediate=False):
        """Join a card transaction, or own the standalone Telegram edit as before."""
        if connection is not None:
            if not connection.in_transaction or not connection.execute("PRAGMA foreign_keys").fetchone()[0]:
                raise sqlite3.ProgrammingError("Member edits require an active transaction and foreign keys")
            yield connection
            return
        with self._connection() as db:
            if immediate:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def set_service_member_tasks(
        self, actor_id: int, service_id: str, name: str, tasks,
        *, connection: sqlite3.Connection | None = None, expected_membership=..., expected_tasks=None,
    ) -> list[str]:
        """Задачи человека в составе задаёт админ служения: дальше «Списки»
        их не меняют. Привязки Telegram — только к выбранным задачам. Без
        задач человек остаётся в составе, но в график не попадает (и
        убирается из составленных графиков)."""
        _validate_positive_id(actor_id, "actor_id")
        name = name.strip() if isinstance(name, str) else ""
        if not name or "\x00" in name:
            raise ValueError("Имя участника обязательно.")
        tasks = list(dict.fromkeys(tasks))
        with self._member_edit(connection, immediate=True) as connection:
            self._require_service_editor(connection, actor_id, service_id)
            registry_relations.check_card(connection, service_id, name, expected_membership)
            registry_relations.check_tasks(connection, service_id, expected_tasks)
            self._require_unambiguous_contact(connection, service_id, name)
            known = {
                row["name"]
                for row in connection.execute(
                    "SELECT name FROM service_tasks WHERE service_id = ?",
                    (service_id,),
                )
            }
            unknown = [task for task in tasks if task not in known]
            if unknown:
                raise ValueError(f"Задача «{unknown[0]}» не найдена.")
            roster_row = member_key_migration.roster_row(connection, service_id, name)
            member = connection.execute(
                "SELECT telegram_id, username FROM service_members "
                "WHERE rowid = ?",
                (roster_row,),
            ).fetchone()
            contact = connection.execute(
                "SELECT telegram_id, username FROM responsible_contacts "
                "WHERE service_id = ? AND name = ? LIMIT 1",
                (service_id, name),
            ).fetchone()
            now = _utc_now()
            # Telegram — из состава, иначе из привязок.
            bound = member if member and member["telegram_id"] else contact
            telegram_id = bound["telegram_id"] if bound else None
            username = (bound["username"] if bound else "") or ""
            if member is None:
                # Был только в привязках «👥 Команда» или в графике —
                # в состав.
                connection.execute(
                    "INSERT INTO service_members (service_id, name, "
                    "telegram_id, username, tasks_json, source, tasks_manual, "
                    "updated_at) VALUES (?, ?, ?, ?, ?, 'manual', 1, ?)",
                    (
                        service_id, name, telegram_id, username,
                        json.dumps(tasks, ensure_ascii=False), now,
                    ),
                )
                self._clear_member_exclusion(connection, service_id, name)
            else:
                connection.execute(
                    "UPDATE service_members SET tasks_json = ?, "
                    "tasks_manual = 1, updated_at = ? "
                    "WHERE rowid = ?",
                    (json.dumps(tasks, ensure_ascii=False), now, roster_row),
                )
                self._retain_manual_members(connection, service_id, name)
            # json_each: список задач может быть и пустым.
            chosen = json.dumps(tasks, ensure_ascii=False)
            connection.execute(
                "DELETE FROM responsible_contacts WHERE service_id = ? "
                "AND telegram_id = ? AND name = ? AND task NOT IN (SELECT value FROM json_each(?))",
                (service_id, telegram_id, name, chosen),
            )
            # Ожидание по @username для снятой задачи вернуло бы её.
            connection.execute(
                "DELETE FROM username_bindings WHERE service_id = ? "
                "AND name = ? AND task != '' "
                "AND task NOT IN (SELECT value FROM json_each(?))",
                (service_id, name, chosen),
            )
            self._drop_from_plans(connection, service_id, name, set(tasks), owner=telegram_id)
            if telegram_id:
                for task in tasks:
                    self._write_contact(
                        connection, actor_id, service_id, task, name,
                        telegram_id, username,
                    )
            self._cleanup_unbound_user_data(connection, service_id)
            self._audit(
                connection, actor_id, "service_member_tasks", service_id,
                {"name": name, "tasks": tasks},
            )
        return tasks

    @staticmethod
    def _mark_days_changed(connection: sqlite3.Connection, service_id: str) -> None:
        """Дни служения изменились — утверждённые графики текущего и
        будущих месяцев надо опубликовать заново."""
        connection.execute(
            "UPDATE schedule_plans SET republish = 1, updated_at = ? "
            "WHERE service_id = ? AND approved_json IS NOT NULL "
            "AND month >= ?",
            (_utc_now(), service_id, _current_month()),
        )

    def set_service_member_day(
        self, actor_id: int, service_id: str, name: str, offset: int | None,
        *, membership_id: int | None = None, connection: sqlite3.Connection | None = None,
    ) -> None:
        """Личный день служения человека: сдвиг от воскресенья (−6…+6,
        None — как у всех)."""
        _validate_positive_id(actor_id, "actor_id")
        if offset is not None and (
            isinstance(offset, bool) or not isinstance(offset, int)
            or not -6 <= offset <= 6
        ):
            raise ValueError("Личный день: от вс −6 до вс +6.")
        with self._member_edit(connection, immediate=True) as connection:
            self._require_service_editor(connection, actor_id, service_id)
            migrated = member_key_migration.installed(connection)
            if membership_id is not None and (not migrated or type(membership_id) is not int or membership_id <= 0):
                raise ValueError("Уточните участника в составе.")
            if migrated and membership_id is None:
                member_key_migration.refresh_pending_members(connection)
                # A legacy Telegram button supplies a label. Resolve once under
                # the write lock and reject ambiguous labels before the UPDATE.
                rowid = member_key_migration.roster_row(connection, service_id, name)
                found = connection.execute(
                    "SELECT membership_id FROM service_members WHERE service_id=? AND rowid=?",
                    (service_id, rowid),
                ).fetchone()
                membership_id = found[0] if found else None
            if migrated:
                row = connection.execute(
                    "SELECT telegram_id FROM service_members WHERE service_id=? AND membership_id=? "
                    "AND membership_id>0 AND name=?", (service_id, membership_id, name),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT telegram_id FROM service_members WHERE service_id=? AND name=?", (service_id, name),
                ).fetchone()
            if row is None:
                raise ValueError(f"«{name}» нет в составе.")
            # Older posts resolve personal days from the live roster. Snapshot it
            # before changing the day, so a real move still appears in the notice.
            # The last Sunday of the preceding month can have assignments
            # up to six days into this month, including across New Year.
            first = date.fromisoformat(_current_month() + "-01")
            earliest_month = (first - timedelta(days=6)).strftime("%Y-%m")
            legacy = connection.execute(
                "SELECT month FROM schedule_plans WHERE service_id=? AND month>=? "
                "AND approved_json IS NOT NULL "
                "AND COALESCE(approved_slot_days_json, '{}')='{}'",
                (service_id, earliest_month),
            ).fetchall()
            previous_people = self.readiness_people(service_id, connection=connection) if legacy else None
            if migrated:
                cursor = connection.execute(
                    "UPDATE service_members SET day_offset=?,updated_at=? "
                    "WHERE service_id=? AND membership_id=? AND day_offset IS NOT ?",
                    (offset, _utc_now(), service_id, membership_id, offset),
                )
            else:
                cursor = connection.execute(
                    "UPDATE service_members SET day_offset=?,updated_at=? "
                    "WHERE service_id=? AND (name=? OR telegram_id=?) AND day_offset IS NOT ?",
                    (offset, _utc_now(), service_id, name, row["telegram_id"], offset),
                )
            if cursor.rowcount == 0:
                return
            if legacy:
                from .schedule_plan import telegram_schedule_snapshot

                for post in legacy:
                    plan = self.get_schedule_plan(service_id, post["month"], connection=connection)
                    self._remember_telegram_schedule(connection, plan, people=previous_people)
                    # The current approval may be newer than the Telegram post.
                    # Keep reminders on the approved day until reapproval.
                    snapshot = telegram_schedule_snapshot(plan, previous_people)
                    if snapshot["window"] is None:
                        connection.execute(
                            "UPDATE schedule_plans SET approved_slot_days_json=? WHERE service_id=? AND month=?",
                            (json.dumps(snapshot["slot_days"], ensure_ascii=False), service_id, post["month"]),
                        )
            self._mark_days_changed(connection, service_id)
            self._audit(
                connection, actor_id, "service_member_day", service_id,
                {"name": name, "day_offset": offset},
            )

    def set_service_member_week_tasks(
        self, actor_id: int, service_id: str, name: str,
        tasks: list[str] | None, *, expected_membership=..., expected_tasks=None,
    ) -> None:
        """Задачи, которые человек берёт в одну неделю (звук + спевка):
        список от двух задач, [] — не связывать, None — как у служения
        (задачи с отметкой «🔗 В одну неделю»)."""
        _validate_positive_id(actor_id, "actor_id")
        if tasks is not None:
            tasks = list(dict.fromkeys(tasks))
            if len(tasks) == 1:
                raise ValueError("В одну неделю — хотя бы две задачи.")
        with self._member_edit(None, immediate=True) as connection:
            self._require_service_editor(connection, actor_id, service_id)
            registry_relations.check_card(connection, service_id, name, expected_membership)
            registry_relations.check_tasks(connection, service_id, expected_tasks)
            known = {
                row["name"] for row in connection.execute(
                    "SELECT name FROM service_tasks WHERE service_id = ?",
                    (service_id,),
                )
            }
            unknown = [task for task in tasks or () if task not in known]
            if unknown:
                raise ValueError(f"Задача «{unknown[0]}» не найдена.")
            migrated = member_key_migration.installed(connection)
            if migrated:
                mid = member_key_migration.current_owner(connection, service_id, name)
                row = connection.execute(
                    "SELECT membership_id FROM service_members WHERE service_id=? AND membership_id=? AND name=?",
                    (service_id, mid, name),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT telegram_id FROM service_members WHERE service_id=? AND name=?",
                    (service_id, name),
                ).fetchone()
            if row is None:
                raise ValueError(f"«{name}» нет в составе.")
            value = None if tasks is None else json.dumps(
                tasks, ensure_ascii=False
            )
            predicate, args = (("membership_id=?", (mid,)) if migrated
                               else ("(name=? OR telegram_id=?)", (name, row["telegram_id"])))
            connection.execute(
                "UPDATE service_members SET week_tasks_json = ?, updated_at = ? "
                f"WHERE service_id=? AND {predicate}",
                (value, _utc_now(), service_id, *args),
            )
            self._audit(
                connection, actor_id, "service_member_week_tasks", service_id,
                {"name": name, "week_tasks": tasks},
            )

    def set_service_member_limit(
        self, actor_id: int, service_id: str, name: str,
        limit: tuple[int, int | None] | None,
        *, connection: sqlite3.Connection | None = None, expected_membership=...,
    ) -> None:
        """Личный лимит служений в месяц: (минимум, максимум или None —
        без верхней границы); None — как у служения."""
        _validate_positive_id(actor_id, "actor_id")
        low, high = limit if limit is not None else (None, None)
        if limit is not None:
            _validate_month_limit(low, high)
        with self._member_edit(connection, immediate=True) as connection:
            self._require_service_editor(connection, actor_id, service_id)
            registry_relations.check_card(connection, service_id, name, expected_membership)
            migrated = member_key_migration.installed(connection)
            if migrated:
                mid = member_key_migration.current_owner(connection, service_id, name)
                row = connection.execute(
                    "SELECT membership_id FROM service_members WHERE service_id=? AND membership_id=? AND name=?",
                    (service_id, mid, name),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT telegram_id FROM service_members WHERE service_id=? AND name=?",
                    (service_id, name),
                ).fetchone()
            if row is None:
                raise ValueError(f"«{name}» нет в составе.")
            predicate, args = (("membership_id=?", (mid,)) if migrated
                               else ("(name=? OR telegram_id=?)", (name, row["telegram_id"])))
            connection.execute(
                "UPDATE service_members SET month_min = ?, month_max = ?, updated_at = ? "
                f"WHERE service_id=? AND {predicate}",
                (low, high, _utc_now(), service_id, *args),
            )
            self._audit(
                connection, actor_id, "service_member_limit", service_id,
                {"name": name, "month_min": low, "month_max": high},
            )

    def record_system_update(self, environment: str, host: str, sha: str, installed_at: str) -> None:
        """Только подтверждённая локальная установка; не запускает backup/refresh."""
        if environment not in ("dev", "test", "prod") or not isinstance(host, str) or not 1 <= len(host) <= 255:
            raise ValueError("Некорректное окружение или хост.")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("Некорректный SHA установки.")
        if not isinstance(installed_at, str):
            raise ValueError("Некорректное время установки.")
        moment = datetime.fromisoformat(installed_at)
        if moment.tzinfo is None:
            raise ValueError("Время установки должно содержать часовой пояс.")
        installed_at = moment.astimezone(timezone.utc).isoformat()
        with self._connection(notify=False) as db:
            db.execute(
                "INSERT OR IGNORE INTO system_release_history VALUES (?, ?, ?, ?, ?)",
                (environment, host, sha, installed_at, _utc_now()),
            )
            db.execute(
                "DELETE FROM system_release_history WHERE environment=? AND host=? "
                "AND rowid NOT IN (SELECT rowid FROM system_release_history WHERE environment=? AND host=? "
                "ORDER BY installed_at DESC, observed_at DESC LIMIT 50)",
                (environment, host, environment, host),
            )

    def store_release_metadata(self, metadata: dict) -> None:
        from .release_info import validate_release

        if not isinstance(metadata, dict):
            raise ValueError("Некорректные сведения о релизе.")
        valid = validate_release(metadata, metadata.get("sha"), metadata.get("branch"))
        if valid is None:
            raise ValueError("Некорректные сведения о релизе.")
        with self._connection(notify=False) as db:
            db.execute(
                "INSERT INTO system_release_metadata VALUES (?, ?, ?, ?) "
                "ON CONFLICT(sha, branch) DO UPDATE SET metadata_json=excluded.metadata_json, observed_at=excluded.observed_at",
                (valid["sha"], valid["branch"], json.dumps(valid), _utc_now()),
            )
            db.execute(
                "DELETE FROM system_release_metadata WHERE branch=? AND rowid NOT IN "
                "(SELECT rowid FROM system_release_metadata WHERE branch=? ORDER BY observed_at DESC, rowid DESC LIMIT 50)",
                (valid["branch"], valid["branch"]),
            )

    def release_metadata(self, sha: str | None, branch: str) -> dict | None:
        from .release_info import validate_release

        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha) or branch not in {"test", "main"}:
            return None
        with self._connection(notify=False) as db:
            row = db.execute(
                "SELECT metadata_json FROM system_release_metadata WHERE sha=? AND branch=?", (sha, branch),
            ).fetchone()
        if row is None:
            return None
        try:
            if not isinstance(row["metadata_json"], str) or len(row["metadata_json"]) > 4096:
                return None
            return validate_release(json.loads(row["metadata_json"]), sha, branch)
        except (TypeError, ValueError):
            return None

    def list_system_updates(self, environment: str, host: str, *, limit: int = 5) -> list[dict]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
            raise ValueError("Количество записей должно быть от 1 до 50.")
        with self._connection() as db:
            history = [dict(row) for row in db.execute(
                "SELECT sha, installed_at FROM system_release_history WHERE environment=? AND host=? "
                "ORDER BY installed_at DESC, observed_at DESC LIMIT ?", (environment, host, limit),
            )]
        for row in history:
            if not isinstance(row["sha"], str) or not re.fullmatch(r"[0-9a-f]{40}", row["sha"]):
                row["sha"] = None
        return history

    @staticmethod
    def _member_aliases(connection, service_id, name) -> list[str]:
        if member_key_migration.installed(connection):
            rowid = member_key_migration.roster_row(connection, service_id, name)
            rows = connection.execute(
                "SELECT b.name FROM service_members a JOIN service_members b USING(service_id,membership_id) "
                "WHERE a.rowid=? AND a.membership_id>0 ORDER BY b.name", (rowid,),
            ).fetchall()
            if rows:
                return [r[0] for r in rows]
        row = connection.execute(
            "SELECT telegram_id FROM service_members WHERE service_id=? AND name=?",
            (service_id, name),
        ).fetchone()
        if row is None or row[0] is None:
            return [name]
        return [r[0] for r in connection.execute(
            "SELECT name FROM service_members WHERE service_id=? AND telegram_id=? ORDER BY name",
            (service_id, row[0]),
        )]

    def member_together(self, service_id: str, name: str) -> dict | None:
        """Одна согласованная пара на Telegram-идентичность внутри служения."""
        with self._connection() as connection:
            return self._member_together(connection, service_id, name)

    def _member_together(self, connection, service_id: str, name: str) -> dict | None:
        if member_key_migration.installed(connection):
            row = connection.execute(
                "SELECT p.peer_service_id AS service_id, p.peer_name AS name FROM service_members r "
                "JOIN member_together p USING(service_id,membership_id) WHERE r.rowid=?",
                (member_key_migration.roster_row(connection, service_id, name),),
            ).fetchone()
            return dict(row) if row else None

        def targets(service, aliases):
            rows = [row for alias in aliases for row in connection.execute(
                "SELECT peer_service_id AS service_id, peer_name AS name "
                "FROM member_together WHERE service_id=? AND name=?", (service, alias),
            )]
            identities = {(row["service_id"], self._member_aliases(
                connection, row["service_id"], row["name"],
            )[0]) for row in rows}
            return rows, identities
        aliases = self._member_aliases(connection, service_id, name)
        rows, identities = targets(service_id, aliases)
        if not rows:
            return None
        peer = dict(rows[0])
        peer_aliases = self._member_aliases(connection, peer["service_id"], peer["name"])
        _, reverse = targets(peer["service_id"], peer_aliases)
        if connection.execute(
            "SELECT 1 FROM service_members a JOIN service_members b ON a.telegram_id=b.telegram_id "
            "WHERE a.service_id=? AND a.name=? AND b.service_id=? AND b.name=?",
            (service_id, name, peer["service_id"], peer["name"]),
        ).fetchone():
            raise ValueError(
                "Оба участника пары привязаны к одному аккаунту Telegram. "
                "Проверьте привязки Telegram этих записей в составе."
            )
        if len(identities) != 1 or reverse != {(service_id, aliases[0])}:
            raise ValueError(
                "У записей одного Telegram-аккаунта настроены разные пары. "
                "Сначала проверьте привязки Telegram этих записей в составе."
            )
        return peer

    def list_member_together(self, service_id: str) -> list[dict]:
        with self._connection() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT name, peer_service_id, peer_name FROM member_together "
                "WHERE service_id = ? ORDER BY name", (service_id,),
            )]

    def together_revision(self, service_id: str, month: str, *, connection=None) -> str | None:
        """Снимок входов связанной группы: защищает сохранение от гонок."""
        with nullcontext(connection) if connection is not None else self._connection() as db:
            if connection is None:
                db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM member_together WHERE service_id=?", (service_id,)).fetchone():
                from . import task_calendar
                revision = task_calendar.revision(db, service_id)
                return f"calendar:{revision}" if revision else None
            services, pending, values = set(), [service_id], []
            while pending:
                current = pending.pop()
                if current in services:
                    continue
                services.add(current)
                rows = db.execute("SELECT * FROM member_together WHERE service_id=? ORDER BY name", (current,)).fetchall()
                values.append(["pairs", current, [dict(row) for row in rows]])
                pending += [row["peer_service_id"] for row in rows]
            for current in sorted(services):
                # Monotonic audit IDs also detect settings changed and restored
                # while a worker was reading the related service.
                audit = db.execute(
                    "SELECT MAX(id) FROM configuration_audit WHERE service_id=?", (current,),
                ).fetchone()[0]
                values.append(["audit_revision", current, audit])
                for table in ("services", "service_members", "service_tasks", "service_task_dependencies", "readiness_settings",
                              "responsible_contacts", "service_replacements"):
                    field = "id" if table == "services" else "service_id"
                    rows = db.execute(f"SELECT * FROM {table} WHERE {field}=? ORDER BY rowid", (current,)).fetchall()
                    values.append([table, current, [dict(row) for row in rows]])
                rows = db.execute("SELECT * FROM readiness_runs WHERE service_id=? AND month=?", (current, month)).fetchall()
                values.append(["runs", current, [dict(row) for row in rows]])
                for row in rows:
                    answers = db.execute(
                        "SELECT run_id, telegram_id, username, full_name, dates_json, answered_at "
                        "FROM readiness_answers WHERE run_id=? ORDER BY telegram_id", (row["id"],),
                    ).fetchall()
                    values.append(["answers", row["id"], [dict(a) for a in answers]])
                plans = db.execute(
                    "SELECT service_id, month, edited, approved_at, updated_at FROM schedule_plans "
                    "WHERE service_id=? AND (month < ? OR (month=? AND (edited=1 OR approved_json IS NOT NULL))) "
                    "ORDER BY month", (current, month, month),
                ).fetchall()
                values.append(["plans", current, [dict(row) for row in plans]])
            return hashlib.sha256(json.dumps(values, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def together_approval_revision(self, service_id: str, month: str, *, connection=None) -> str | None:
        """Approval inputs only: votes and peers' unpublished edits cannot stale a confirmation."""
        with nullcontext(connection) if connection is not None else self._connection() as db:
            if connection is None:
                db.execute("BEGIN")
            links = [dict(row) for row in db.execute(
                "SELECT name, peer_service_id, peer_name FROM member_together "
                "WHERE service_id=? AND peer_service_id<>? ORDER BY name",
                (service_id, service_id),
            )]
            if not links:
                return None
            values = [["pairs", links]]
            for current in sorted({service_id, *(link["peer_service_id"] for link in links)}):
                row = db.execute("SELECT name FROM services WHERE id=?", (current,)).fetchone()
                values.append(["name", current, row["name"] if row else None])
                # Identity aliases and fallback dates are resolved from the current catalog.
                for table in ("service_members", "responsible_contacts", "service_tasks"):
                    rows = db.execute(f"SELECT * FROM {table} WHERE service_id=? ORDER BY rowid", (current,)).fetchall()
                    values.append([table, current, [dict(row) for row in rows]])
                fields = (
                    "month, tasks_json, slots_json, days_json, approved_json, approved_at, "
                    "approved_tasks_json, approved_days_json, approved_slot_days_json, approved_fixed_days_json"
                    if current == service_id else
                    "month, approved_json, approved_at, approved_tasks_json, approved_days_json, "
                    "approved_slot_days_json, approved_fixed_days_json"
                )
                rows = db.execute(
                    f"SELECT {fields} FROM schedule_plans WHERE service_id=? AND month=?"
                    + ("" if current == service_id else " AND approved_json IS NOT NULL"),
                    (current, month),
                ).fetchall()
                values.append(["plan", current, [dict(row) for row in rows]])
                rows = db.execute(
                    "SELECT * FROM service_replacements WHERE service_id=? ORDER BY rowid", (current,),
                ).fetchall()
                values.append(["replacements", current, [dict(row) for row in rows]])
            return hashlib.sha256(json.dumps(values, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def check_together_revision(self, service_id: str, expected: dict | None, *, connection=None) -> None:
        """Check again inside the write transaction; None preserves non-UI callers."""
        if expected is not None and any(
            self.together_approval_revision(service_id, month, connection=connection) != revision
            for month, revision in expected.items()
        ):
            raise StaleTogetherConfirmation(
                "Связанные графики или настройки изменились. Проверьте предупреждение заново."
            )

    def set_member_together(
        self, actor_id: int, service_id: str, name: str,
        peer_service_id: str | None = None, peer_name: str | None = None,
        *, expected_peer=_UNSET, expected_membership=..., expected_peer_id=..., connection: sqlite3.Connection | None = None,
    ) -> None:
        """Атомарно заменить/удалить пару с проверкой прав на оба служения."""
        _validate_positive_id(actor_id, "actor_id")
        if (peer_service_id is None) != (peer_name is None):
            raise ValueError("Выберите служение и участника.")
        if (service_id, name) == (peer_service_id, peer_name):
            raise ValueError("Выберите другого участника.")
        with self._member_edit(connection, immediate=True) as connection:
            self._require_service_editor(connection, actor_id, service_id)
            registry_relations.check_card(connection, service_id, name, expected_membership)
            if peer_service_id is not None:
                registry_relations.check_card(connection, peer_service_id, peer_name, expected_peer_id)
            if not connection.execute(
                "SELECT 1 FROM service_members WHERE service_id = ? AND name = ?",
                (service_id, name),
            ).fetchone():
                raise ValueError("Участник больше не входит в состав.")
            aliases = self._member_aliases(connection, service_id, name)
            old_rows = [row for alias in aliases
                        if (row := registry_relations.pair_for_alias(connection, service_id, alias))]
            peer_identities = {
                (row["peer_service_id"], self._member_aliases(
                    connection, row["peer_service_id"], row["peer_name"],
                )[0]) for row in old_rows
            }
            if len(peer_identities) > 1:
                raise ValueError(
                    "У записей одного Telegram-аккаунта настроены разные пары. "
                    "Сначала проверьте привязки Telegram этих записей в составе."
                )
            old = old_rows[0] if old_rows else None
            actual_peer = ({"service_id": old["peer_service_id"], "name": old["peer_name"]}
                           if old else None)
            if expected_peer is not _UNSET and expected_peer != actual_peer:
                raise ValueError("Настройка изменилась. Откройте пару заново.")
            for row in old_rows:
                self._require_service_editor(connection, actor_id, row["peer_service_id"])
            if peer_service_id is not None:
                self._require_service_editor(connection, actor_id, peer_service_id)
                if not connection.execute(
                    "SELECT 1 FROM service_members m JOIN services s ON s.id=m.service_id "
                    "WHERE m.service_id=? AND m.name=? AND s.archived=0 AND s.enabled=1",
                    (peer_service_id, peer_name),
                ).fetchone():
                    raise ValueError("Выбранный участник или служение больше недоступны.")
                ids = [row[0] for row in connection.execute(
                    "SELECT telegram_id FROM service_members WHERE "
                    "(service_id=? AND name=?) OR (service_id=? AND name=?)",
                    (service_id, name, peer_service_id, peer_name),
                )]
                if len(ids) == 2 and ids[0] is not None and ids[0] == ids[1]:
                    raise ValueError("Выберите другого человека, а не его запись в другом служении.")
                peer_aliases = self._member_aliases(connection, peer_service_id, peer_name)
                for alias in peer_aliases:
                    occupied = registry_relations.pair_for_alias(connection, peer_service_id, alias)
                    if occupied and (occupied["peer_service_id"] != service_id
                                     or occupied["peer_name"] not in aliases):
                        raise ValueError("У выбранного участника уже настроена другая пара.")
            member_key_migration.remove_pair(connection, service_id, name, aliases)
            if peer_service_id is not None:
                now = _utc_now()
                member_key_migration.insert_pair(
                    connection, service_id, name, peer_service_id, peer_name, actor_id, now,
                )
            self._audit(connection, actor_id, "member_together", service_id,
                        {"name": name, "peer_service_id": peer_service_id,
                         "peer_name": peer_name})

    def _prepare_pair_removal(self, connection, actor_id: int, service_id: str, name: str) -> None:
        row = registry_relations.pair_for_alias(connection, service_id, name)
        if row is None:
            return  # Removing an unpaired name cannot cascade to a pair.
        survivors = [alias for alias in self._member_aliases(connection, service_id, name) if alias != name]
        if not survivors:
            self._require_service_editor(connection, actor_id, row["peer_service_id"])
            return
        # Reject ambiguous legacy bindings before moving either endpoint.
        self._member_together(connection, service_id, name)
        if any(registry_relations.pair_for_alias(connection, service_id, alias) for alias in survivors):
            return  # A second, equivalent pair already represents both identities.
        member_key_migration.move_pair(connection, service_id, name, survivors[0])

    def remove_service_member(
        self, actor_id: int, service_id: str, name: str,
        *, connection: sqlite3.Connection | None = None, expected_membership=...,
    ) -> bool:
        """Убирает человека из состава служения вместе с привязками к
        задачам. Файл его больше не вернёт, пока человека не добавят в боте
        снова (даже если сейчас его нет в «Списках» — он может появиться
        там позже). True — он есть в «Списках»."""
        _validate_positive_id(actor_id, "actor_id")
        with self._member_edit(connection, immediate=True) as connection:
            self._require_service_editor(connection, actor_id, service_id)
            registry_relations.check_card(connection, service_id, name, expected_membership)
            previous_account = self._require_unambiguous_contact(
                connection, service_id, name, legacy_roster=True,
            )
            owner = member_key_migration.current_owner(connection, service_id, name)
            self._prepare_pair_removal(connection, actor_id, service_id, name)
            roster_row = member_key_migration.roster_row(connection, service_id, name)
            member = connection.execute(
                "SELECT in_list FROM service_members WHERE rowid = ?", (roster_row,),
            ).fetchone()
            removed = connection.execute(
                "DELETE FROM service_members WHERE rowid = ?", (roster_row,),
            ).rowcount + connection.execute(
                "DELETE FROM responsible_contacts "
                "WHERE service_id = ? AND telegram_id = ? AND name = ?",
                (service_id, previous_account, name),
            ).rowcount
            if not removed:
                raise ValueError(f"«{name}» нет в составе.")
            self._drop_username_binding(connection, service_id, name)
            member_key_migration.exclude(connection, service_id, name, _utc_now(), owner)
            self._drop_from_plans(connection, service_id, name, owner=previous_account)
            self._cleanup_unbound_user_data(connection, service_id)
            self._audit(
                connection, actor_id, "service_member_removed", service_id,
                {"name": name},
            )
        return bool(member and member["in_list"])

    @staticmethod
    def _drop_from_plans(
        connection: sqlite3.Connection, service_id: str, name: str,
        kept_tasks=None, *, owner,
    ) -> None:
        """Убирает человека из рабочих копий графиков служения: из всех
        задач или (kept_tasks) из задач, которых у него больше нет.
        Опубликованная копия остаётся — правка станет видна как
        неопубликованная."""
        from .personal_delivery import draft_owner_accounts

        if member_key_migration.installed(connection):
            from .draft_ownership import check_draft_owners
            check_draft_owners(connection, service_id, name, kept_tasks or (), account=owner)

        # A confirmed account change may leave the former key in a draft.
        # A namesake's numeric suffix alone is never evidence of ownership.
        accounts = draft_owner_accounts(connection, owner) if owner else ()
        owner_keys = {name, f"{name} · {owner or 'без Telegram'}"}
        if accounts and accounts[0] == owner:
            owner_keys.update(f"{name} · {account}" for account in accounts)

        for row in connection.execute(
            "SELECT month, slots_json, days_json, editor_owners_json FROM schedule_plans "
            "WHERE service_id = ?",
            (service_id,),
        ).fetchall():
            slots = json.loads(row["slots_json"])
            changed = False
            serving: dict[str, set[str]] = {}
            for day, tasks in slots.items():
                for task, people in tasks.items():
                    if kept_tasks is None or task not in kept_tasks:
                        kept = [key for key in people if key not in owner_keys]
                        if kept != people:
                            tasks[task] = kept
                            changed = True
                    for key in tasks[task]:
                        serving.setdefault(day, set()).add(key)
            # И разовые дни там, где его больше нет, — иначе вернувшийся
            # получил бы старый день.
            days = {}
            for day, people_days in json.loads(
                row["days_json"] or "{}"
            ).items():
                def stays(key: str) -> bool:
                    person, task = split_day_key(key)
                    if person not in owner_keys:
                        return True
                    # Разовый день задачи — пока человек в этой задаче.
                    if task is not None:
                        return person in slots.get(day, {}).get(task, [])
                    return person in serving.get(day, set())

                kept_days = {
                    key: offset for key, offset in people_days.items()
                    if stays(key)
                }
                changed |= kept_days != people_days
                if kept_days:
                    days[day] = kept_days
            if changed:
                owners = row["editor_owners_json"]
                if owners is not None:
                    owners = ServiceRegistry._editor_owners_json(slots, (), json.loads(owners))
                connection.execute(
                    "UPDATE schedule_plans SET slots_json = ?, "
                    "days_json = ?, editor_owners_json = ?, edited = 1, updated_at = ? "
                    "WHERE service_id = ? AND month = ?",
                    (
                        json.dumps(slots, ensure_ascii=False),
                        json.dumps(days, ensure_ascii=False), owners, _utc_now(),
                        service_id, row["month"],
                    ),
                )

    @staticmethod
    def _clear_member_exclusion(
        connection: sqlite3.Connection, service_id: str, name: str,
    ) -> None:
        """Человека снова добавили в боте — «Списки» снова его ведут."""
        member_key_migration.clear_exclusion(connection, service_id, name)

    def _one_off_assignments(self, connection, service_id, day):
        """Resolve saved owners on their actual dates, including shifted Sundays."""
        from .schedule_plan import _approved_identities

        rows = connection.execute(
            "SELECT * FROM schedule_plans WHERE service_id=? AND approved_json IS NOT NULL "
            "AND (approved_one_off_json IS NOT NULL OR approved_exceptions_json IS NOT NULL) "
            "AND month BETWEEN ? AND ?",
            (service_id, (day - timedelta(days=7)).strftime("%Y-%m"),
             (day + timedelta(days=7)).strftime("%Y-%m")),
        ).fetchall()
        if not rows:
            return [], {}
        people = self.readiness_people(service_id, connection=connection)
        items = [
            item for row in rows for item in _approved_identities(self._schedule_plan(row), people)
            if item["date"] == day.isoformat()
        ]
        return items, {person["key"]: person for person in people}

    def one_off_contacts(self, service_id: str, day: date) -> dict:
        """A single mention cannot choose between simultaneous namesakes."""
        return {
            key: contacts[0] if len(contacts) == 1 else {}
            for key, contacts in self.one_off_recipients(service_id, day).items()
        }

    def _conflicting_contacts(self, db, service, event_date):
        from .personal_delivery import effective_contact_conflicts

        return effective_contact_conflicts(self, db, service, event_date)

    def one_off_recipients(self, service_id: str, day: date) -> dict:
        """Keep all assigned accounts for personal reminders, including regular namesakes."""
        with self._connection(notify=False) as db:
            if not db.in_transaction:
                db.execute("BEGIN")
            items, people = self._one_off_assignments(db, service_id, day)
            conflicts = self._conflicting_contacts(db, service_id, day.isoformat())
            # Match the ownership check for confirmations. A task may have
            # just one contact, yet a different roster member has this name.
            duplicates = {
                (row[0], row[1]) for row in db.execute(
                    "SELECT task,name FROM responsible_contacts WHERE service_id=:sid AND name IN ("
                    "SELECT name FROM ("
                    "SELECT name,telegram_id FROM responsible_contacts WHERE service_id=:sid "
                    "UNION SELECT name,telegram_id FROM service_members WHERE service_id=:sid "
                    "AND (telegram_id IS NOT NULL OR :projected)"
                    ") GROUP BY name HAVING COUNT(*)>1)",
                    {"sid": service_id, "projected": self._has_identity_projection(db)},
                )
            }
            if not items and not duplicates:
                return {(task, name): [{}] for task, name, _ in conflicts}
            if not people:
                people = {p["key"]: p for p in self.readiness_people(service_id, connection=db)}
            strict = self.effective_assignments(
                service_id, day.isoformat(), keyed=True, connection=db, resolve_aliases=False,
            ) if duplicates else {}
            shown = self.effective_assignments(service_id, day.isoformat(), connection=db) if duplicates else {}
            assigned = self.effective_assignments(
                service_id, day.isoformat(), keyed=True, connection=db,
            ) if items else {}
            replaced = {
                (row["source_sunday"], row["task"], row["old_name"])
                for row in self.list_replacements(service_id, day.isoformat(), connection=db, include_source=True)
            }
            current_ids = {prior: p["telegram_id"] for p in people.values()
                           for prior in p.get("previous_telegram_ids", ())}
        recipients = {}
        for item in items:
            task, name = item["task"], item["name"]
            if (item["sunday"], task, name) in replaced:
                continue
            # Keyed events already resolve each exception by its approved Telegram ID.
            contacts = recipients.setdefault((task, name), [])
            source = strict if (task, name) in duplicates else assigned
            for key in source.get(task, ()):
                person = people.get(key)
                if not person or person["name"] != name or not person["in_roster"] or not person["telegram_id"]:
                    continue
                contact = {
                    "task": task, "name": name, "telegram_id": person["telegram_id"],
                    "username": person["username"], "short_name": person.get("short_name"),
                }
                if contact not in contacts:
                    contacts.append(contact)
            # A missing assignee must remain visible alongside any valid namesake.
            account = item["telegram_id"] or people.get(item["key"], {}).get("telegram_id")
            account = current_ids.get(account, account)
            if not any(contact.get("telegram_id") == account for contact in contacts):
                contacts.append({})
        # A regular slot may carry a frozen account key even without a
        # one-off exception. Do not infer this account from a bare alias.
        for task, name in sorted(duplicates):
            if (task, name) in recipients:
                # The one-off pass already kept all owners in approved order.
                continue
            for key in strict.get(task, ()):
                person = people.get(key)
                if (person and person["name"] == name and person["telegram_id"]
                        and person["in_roster"] and task in person["tasks"]):
                    contact = {"task": task, "name": name, "telegram_id": person["telegram_id"],
                               "username": person["username"], "short_name": person.get("short_name")}
                    recipients.setdefault((task, name), []).append(contact)
            if name in shown.get(task, ()):
                # Mask a misleading contact even in consumers that fall back
                # to a task-specific lookup when no override is present.
                recipients.setdefault((task, name), [{}])
        for task, name, account in conflicts:
            contacts = recipients.get((task, name), ())
            recipients[task, name] = [c for c in contacts if c.get("telegram_id") != account] or [{}]
        return recipients

    @staticmethod
    def _one_off_snapshot(plan, offsets, people, *, editor):
        # Telegram may reapprove an unrelated edit or a move of an existing assignment.
        prior = {(entry["sunday"], entry["task"], entry["key"]): entry
                 for entry in plan.get("approved_one_off", ())}
        if not editor and not prior:
            return None
        by_key = {person["key"]: person for person in people}
        result = []
        for day, tasks in offsets.items():
            for task, members in tasks.items():
                for key, offset in members.items():
                    previous = prior.get((day, task, key))
                    person = by_key.get(key)
                    if (person and task in person["tasks"]
                            and (editor or not previous or not previous["telegram_id"]
                                 or previous["telegram_id"] == person["telegram_id"])):
                        continue
                    if editor and person:
                        previous = {"sunday": day, "task": task, "key": key, "name": person["name"],
                                    "telegram_id": person["telegram_id"]}
                    if previous:
                        actual = date.fromisoformat(day) + timedelta(days=offset)
                        result.append({**previous, "date": actual.isoformat()})
        return json.dumps(result, ensure_ascii=False) if result else None

    def ensure_member_contacts(self, service_id: str, assignments, *, one_off=()) -> None:
        """Создаёт привязки «задача + имя» для привязанных людей служения.

        assignments — {задача: [имена] | {"names": [...]}} из графика. Новая
        задача человека в графике сразу считается привязанной. Чужие
        привязки (то же имя у другого Telegram ID) не меняются.
        """
        with self._connection() as connection:
            for task, info in assignments.items():
                if isinstance(info, dict):
                    if info.get("is_informational"):
                        continue
                    names = info.get("names", [])
                else:
                    names = info
                for name in names:
                    if (task, name) in one_off:
                        continue
                    self._ensure_member_task_contacts(
                        connection, service_id, name, (task,),
                        scheduled_names=names,
                    )

    @staticmethod
    def _ensure_member_task_contacts(
        connection: sqlite3.Connection,
        service_id: str,
        name: str,
        tasks,
        scheduled_names=None,
    ) -> None:
        """scheduled_names — имена задачи в графике. Привязка этого Telegram
        под другим именем, которого в графике задачи уже нет (человека
        переименовали), переходит на имя из графика.
        """
        # Задачи, заданные в боте, график и «Списки» не расширяют.
        member = connection.execute(
            "SELECT telegram_id, username FROM service_members "
            "WHERE service_id = ? AND name = ? AND telegram_id IS NOT NULL "
            "AND tasks_manual = 0",
            (service_id, name),
        ).fetchone()
        if member is None:
            return
        actor = connection.execute(
            "SELECT telegram_id FROM super_admins ORDER BY created_at LIMIT 1"
        ).fetchone()
        for task in tasks:
            # A bare name from a workbook cannot resolve a different
            # account already assigned to this task.
            if connection.execute(
                "SELECT 1 FROM responsible_contacts WHERE service_id=? AND task=? AND name=? AND telegram_id!=?",
                (service_id, task, name, member["telegram_id"]),
            ).fetchone():
                continue
            if scheduled_names is not None:
                # Переименование подтверждают «Списки»: новое имя в списке,
                # старого там нет. Иначе (варианты написания, разные даты)
                # привязка не переходит между именами.
                connection.execute(
                    "UPDATE OR IGNORE responsible_contacts SET name = ? "
                    "WHERE service_id = ? AND task = ? AND telegram_id = ? "
                    f"AND name NOT IN ({', '.join('?' for _ in scheduled_names)}) "
                    "AND name NOT IN (SELECT name FROM service_members "
                    "WHERE service_id = ? AND in_list = 1) "
                    "AND EXISTS (SELECT 1 FROM service_members "
                    "WHERE service_id = ? AND name = ? AND in_list = 1)",
                    (
                        name, service_id, task, member["telegram_id"],
                        *scheduled_names, service_id, service_id, name,
                    ),
                )
            connection.execute(
                """
                INSERT OR IGNORE INTO responsible_contacts (rowid,
                    service_id, task, name, telegram_id, username,
                    updated_by, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    delivery_key_migration.contact_row(connection, service_id, task, name, member["telegram_id"]),
                    service_id, task, name, member["telegram_id"],
                    member["username"],
                    actor["telegram_id"] if actor else member["telegram_id"],
                    _utc_now(),
                ),
            )

    def get_user_notifications_enabled(
        self, actor_id: int, service_id: str
    ) -> bool:
        return self.is_user_notifications_enabled(actor_id, service_id)

    def is_user_notifications_enabled(
        self, actor_id: int, service_id: str
    ) -> bool:
        _validate_positive_id(actor_id, "actor_id")
        with self._connection() as connection:
            self._require_service(connection, service_id)
            row = connection.execute(
                "SELECT enabled "
                "FROM user_notification_prefs "
                "WHERE service_id = ? AND actor_id = ?",
                (service_id, actor_id),
            ).fetchone()
        return bool(row["enabled"]) if row else False

    def set_user_notifications_enabled(
        self, actor_id: int, service_id: str, enabled: bool
    ) -> None:
        _validate_positive_id(actor_id, "actor_id")
        if not isinstance(enabled, bool):
            raise ValueError("enabled должен быть bool")
        with self._connection() as connection:
            self._require_service(connection, service_id)
            registered = connection.execute(
                "SELECT 1 FROM responsible_contacts "
                "WHERE service_id = ? AND telegram_id = ? LIMIT 1",
                (service_id, actor_id),
            ).fetchone()
            if registered is None:
                raise ValueError(
                    "Пользователь не привязан к задачам этого служения"
                )
            current = connection.execute(
                "SELECT enabled "
                "FROM user_notification_prefs "
                "WHERE service_id = ? AND actor_id = ?",
                (service_id, actor_id),
            ).fetchone()
            if current is not None and bool(
                current["enabled"]
            ) == enabled:
                return
            if current is None and not enabled:
                return
            connection.execute(
                """
                INSERT INTO user_notification_prefs (
                    service_id, actor_id, enabled
                ) VALUES (?, ?, ?)
                ON CONFLICT(actor_id, service_id) DO UPDATE SET
                    enabled = excluded.enabled
                """,
                (service_id, actor_id, int(enabled)),
            )
            self._audit(
                connection,
                actor_id,
                "user_notification_preference_updated",
                service_id,
                {"enabled": enabled},
            )

    def set_user_notifications_all(
        self, actor_id: int, enabled: bool
    ) -> None:
        _validate_positive_id(actor_id, "actor_id")
        if not isinstance(enabled, bool):
            raise ValueError("enabled должен быть bool")
        with self._connection() as connection:
            services = connection.execute(
                "SELECT DISTINCT service_id FROM responsible_contacts "
                "WHERE telegram_id = ? AND service_id IN (SELECT id FROM services WHERE archived = 0) "
                "ORDER BY service_id",
                (actor_id,),
            ).fetchall()
            for row in services:
                current = connection.execute(
                    "SELECT enabled FROM user_notification_prefs "
                    "WHERE service_id = ? AND actor_id = ?",
                    (row["service_id"], actor_id),
                ).fetchone()
                if current is not None and bool(current["enabled"]) == enabled:
                    continue
                connection.execute(
                    """
                    INSERT INTO user_notification_prefs (
                        service_id, actor_id, enabled
                    ) VALUES (?, ?, ?)
                    ON CONFLICT(actor_id, service_id) DO UPDATE SET
                        enabled = excluded.enabled
                    WHERE enabled != excluded.enabled
                    """,
                    (row["service_id"], actor_id, int(enabled)),
                )
                self._audit(
                    connection,
                    actor_id,
                    "user_notification_preference_updated",
                    row["service_id"],
                    {"enabled": enabled, "bulk": True},
                )

    def list_users_with_notifications_enabled(
        self, service_id: str
    ) -> list[int]:
        with self._connection() as connection:
            self._require_service(connection, service_id)
            rows = connection.execute(
                """
                SELECT DISTINCT preferences.actor_id
                FROM user_notification_prefs AS preferences
                JOIN responsible_contacts AS contacts
                  ON contacts.service_id = preferences.service_id
                 AND contacts.telegram_id = preferences.actor_id
                WHERE preferences.service_id = ?
                  AND preferences.enabled = 1
                ORDER BY preferences.actor_id
                """,
                (service_id,),
            ).fetchall()
        return [row["actor_id"] for row in rows]

    def list_user_services(self, actor_id: int) -> list[str]:
        _validate_positive_id(actor_id, "actor_id")
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT DISTINCT service_id FROM responsible_contacts "
                "WHERE telegram_id = ? AND service_id IN (SELECT id FROM services WHERE archived = 0) "
                "ORDER BY service_id",
                (actor_id,),
            ).fetchall()
        return [row["service_id"] for row in rows]

    def list_user_summary_services(self, actor_id: int) -> list[str]:
        """Служения с привязками или участником, чьи задачи может добавить график."""
        _validate_positive_id(actor_id, "actor_id")
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT service_id FROM responsible_contacts WHERE telegram_id=? "
                "AND service_id IN (SELECT id FROM services WHERE archived=0) "
                "UNION SELECT service_id FROM service_members WHERE telegram_id=? "
                "AND service_id IN (SELECT id FROM services WHERE archived=0) "
                "ORDER BY service_id",
                (actor_id, actor_id),
            ).fetchall()
        return [row["service_id"] for row in rows]

    def list_user_tasks(self, actor_id: int, service_id: str) -> list[str]:
        """Return only tasks to which this user is currently assigned."""
        _validate_positive_id(actor_id, "actor_id")
        with self._connection() as connection:
            self._require_service(connection, service_id)
            rows = connection.execute(
                "SELECT DISTINCT task FROM responsible_contacts "
                "WHERE telegram_id = ? AND service_id = ? ORDER BY task",
                (actor_id, service_id),
            ).fetchall()
        return sort_tasks_for_display([row["task"] for row in rows], service_id)

    MONTH_SUMMARY_DEFAULTS = {
        "enabled": False, "reminder_days": 1, "reminder_time": "18:00",
    }

    def get_month_summary(self, telegram_id: int) -> dict:
        """Настройка сводки на месяц (этап 4.1); без записи — по умолчанию."""
        _validate_positive_id(telegram_id, "telegram_id")
        with self._connection() as connection:
            row = connection.execute(
                "SELECT enabled, reminder_days, reminder_time "
                "FROM user_month_summaries WHERE telegram_id = ?",
                (telegram_id,),
            ).fetchone()
        if row is None:
            return dict(self.MONTH_SUMMARY_DEFAULTS)
        return {**dict(row), "enabled": bool(row["enabled"])}

    def set_month_summary(
        self,
        telegram_id: int,
        *,
        enabled: bool | None = None,
        days: int | None = None,
        time: str | None = None,
    ) -> dict:
        current = self.get_month_summary(telegram_id)
        new = {
            "enabled": current["enabled"] if enabled is None else enabled,
            "reminder_days": current["reminder_days"] if days is None else days,
            "reminder_time": current["reminder_time"] if time is None else time,
        }
        if not isinstance(new["enabled"], bool):
            raise ValueError("enabled должен быть логическим значением")
        self._validate_group_reminder_values(
            new["reminder_days"], new["reminder_time"], None
        )
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO user_month_summaries "
                "(telegram_id, enabled, reminder_days, reminder_time, updated_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(telegram_id) DO UPDATE SET "
                "enabled = excluded.enabled, "
                "reminder_days = excluded.reminder_days, "
                "reminder_time = excluded.reminder_time, "
                "updated_at = excluded.updated_at",
                (
                    telegram_id, int(new["enabled"]), new["reminder_days"],
                    new["reminder_time"], _utc_now(),
                ),
            )
        return new

    def list_enabled_month_summaries(self) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT telegram_id, reminder_days, reminder_time "
                "FROM user_month_summaries WHERE enabled = 1 "
                "ORDER BY telegram_id"
            ).fetchall()
        return [dict(row) for row in rows]

    def is_month_summary_delivered(self, telegram_id: int, month: str) -> bool:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM month_summary_deliveries "
                "WHERE telegram_id = ? AND month = ?",
                (telegram_id, month),
            ).fetchone()
        return row is not None

    def claim_month_summary(self, telegram_id: int, month: str) -> bool:
        """Отметка доставки по (пользователь, месяц); False — уже отмечено."""
        with self._connection(notify=False) as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO month_summary_deliveries "
                "(telegram_id, month, delivered_at) VALUES (?, ?, ?)",
                (telegram_id, month, _utc_now()),
            )
        return cursor.rowcount > 0

    def release_month_summary(self, telegram_id: int, month: str) -> None:
        """Снимает отметку, если сводку отправить не удалось."""
        with self._connection(notify=False) as connection:
            connection.execute(
                "DELETE FROM month_summary_deliveries "
                "WHERE telegram_id = ? AND month = ?",
                (telegram_id, month),
            )

    def list_user_assignments(self, actor_id: int) -> list[dict]:
        """Return every (service, task, schedule name) linked to this user."""
        _validate_positive_id(actor_id, "actor_id")
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT service_id, task, name FROM responsible_contacts "
                "WHERE telegram_id = ? AND service_id IN (SELECT id FROM services WHERE archived = 0) "
                "ORDER BY service_id, task, name",
                (actor_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_user_notifications_state(self, actor_id: int) -> dict:
        _validate_positive_id(actor_id, "actor_id")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT services.id AS service_id,
                       COALESCE(preferences.enabled, 0) AS enabled,
                       COUNT(DISTINCT texts.id) AS texts_count,
                       COUNT(DISTINCT schedules.id) AS schedules_count
                FROM responsible_contacts AS contacts
                JOIN services ON services.id = contacts.service_id
                LEFT JOIN user_notification_prefs AS preferences
                  ON preferences.service_id = contacts.service_id
                 AND preferences.actor_id = contacts.telegram_id
                LEFT JOIN user_reminder_texts AS texts
                  ON texts.actor_id = contacts.telegram_id
                 AND texts.service_id = contacts.service_id
                LEFT JOIN user_reminder_schedules AS schedules
                  ON schedules.text_id = texts.id
                WHERE contacts.telegram_id = ? AND services.archived = 0
                GROUP BY services.id, preferences.enabled
                ORDER BY services.id
                """,
                (actor_id,),
            ).fetchall()
        per_service = [
            {
                "service_id": row["service_id"],
                "enabled": bool(row["enabled"]),
                "texts_count": row["texts_count"],
                "schedules_count": row["schedules_count"],
            }
            for row in rows
        ]
        enabled_count = sum(item["enabled"] for item in per_service)
        return {
            "total_services": len(per_service),
            "enabled_count": enabled_count,
            "disabled_count": len(per_service) - enabled_count,
            "per_service": per_service,
        }

    def list_user_texts(self, actor_id: int, service_id: str) -> list[dict]:
        _validate_positive_id(actor_id, "actor_id")
        with self._connection() as connection:
            self._require_service(connection, service_id)
            rows = connection.execute(
                "SELECT id, actor_id, service_id, task, body, created_at "
                "FROM user_reminder_texts "
                "WHERE actor_id = ? AND service_id = ? ORDER BY task",
                (actor_id, service_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_user_text(
        self, actor_id: int, service_id: str, task: str
    ) -> dict | None:
        _validate_positive_id(actor_id, "actor_id")
        with self._connection() as connection:
            if not connection.in_transaction:
                connection.execute("BEGIN")
            self._require_service(connection, service_id)
            row = connection.execute(
                "SELECT id, actor_id, service_id, task, body, created_at "
                "FROM user_reminder_texts "
                "WHERE id = ?",
                (registry_relations.personal_rule(connection, actor_id, service_id, task.strip()),),
            ).fetchone()
        return dict(row) if row else None

    def upsert_user_text(
        self, actor_id: int, service_id: str, task: str, body: str | None
    ) -> int:
        _validate_positive_id(actor_id, "actor_id")
        task = task.strip()
        if not task:
            raise ValueError("Название задачи обязательно")
        if body is not None:
            if not isinstance(body, str) or not body.strip():
                raise ValueError("Текст уведомления не может быть пустым")
            validate_notification_template(
                body, PERSONAL_TEMPLATE_FIELDS, "Личный шаблон пользователя"
            )
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service(connection, service_id)
            registered = registry_relations.personal_rule(connection, actor_id, service_id, task, contact=True)
            if registered is None:
                raise ValueError(
                    "Пользователь не привязан к этой задаче"
                )
            existing = registry_relations.personal_rule(connection, actor_id, service_id, task)
            cursor = connection.execute(
                """
                INSERT INTO user_reminder_texts (rowid,
                    actor_id, service_id, task, body
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(rowid) DO UPDATE SET
                    body = excluded.body
                """,
                (
                    existing,
                    actor_id, service_id, task, body),
            )
            text_id = existing if existing is not None else cursor.lastrowid
            self._audit(
                connection,
                actor_id,
                "user_reminder_text_updated",
                service_id,
                {"task": task, "body_overridden": body is not None},
            )
        return text_id

    def reset_user_text(
        self, actor_id: int, service_id: str, task: str
    ) -> None:
        _validate_positive_id(actor_id, "actor_id")
        task = task.strip()
        if not task:
            raise ValueError("Название задачи обязательно")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service(connection, service_id)
            cursor = connection.execute(
                "UPDATE user_reminder_texts SET body = NULL "
                "WHERE id = ?",
                (registry_relations.personal_rule(connection, actor_id, service_id, task),),
            )
            if cursor.rowcount == 0:
                raise ValueError("Личный текст не найден")
            self._audit(
                connection,
                actor_id,
                "user_reminder_text_updated",
                service_id,
                {"task": task, "body_overridden": False},
            )

    def ensure_user_text(
        self, actor_id: int, service_id: str, task: str
    ) -> int:
        _validate_positive_id(actor_id, "actor_id")
        task = task.strip()
        if not task:
            raise ValueError("Название задачи обязательно")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service(connection, service_id)
            return self._ensure_personal_rule(connection, actor_id, service_id, task)

    @staticmethod
    def _ensure_personal_rule(connection, actor_id, service_id, task):
        """Resolve a single issue inside the caller's write transaction."""
        registered = registry_relations.personal_rule(connection, actor_id, service_id, task, contact=True)
        if registered is None:
            raise ValueError("Пользователь не привязан к этой задаче")
        existing = registry_relations.personal_rule(connection, actor_id, service_id, task)
        if existing is not None:
            return existing
        return connection.execute(
            "INSERT INTO user_reminder_texts (actor_id, service_id, task, body) VALUES (?, ?, ?, NULL)",
            (actor_id, service_id, task),
        ).lastrowid

    def delete_user_text(
        self, actor_id: int, service_id: str, task: str
    ) -> None:
        _validate_positive_id(actor_id, "actor_id")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service(connection, service_id)
            connection.execute(
                "DELETE FROM user_reminder_texts "
                "WHERE id = ?",
                (registry_relations.personal_rule(connection, actor_id, service_id, task.strip()),),
            )

    _SCHEDULE_COLUMNS = (
        "id, text_id, reminder_days, reminder_time, enabled, origin, body"
    )

    def list_schedules(self, text_id: int) -> list[dict]:
        _validate_positive_id(text_id, "text_id")
        with self._connection() as connection:
            rows = connection.execute(
                f"SELECT {self._SCHEDULE_COLUMNS} "
                "FROM user_reminder_schedules WHERE text_id = ? ORDER BY id",
                (text_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_user_service_schedules(
        self, actor_id: int, service_id: str
    ) -> list[dict]:
        """Все личные напоминания человека в служении (с задачей)."""
        _validate_positive_id(actor_id, "actor_id")
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT s.id, s.text_id, s.reminder_days, s.reminder_time, "
                "s.enabled, s.origin, s.body, t.task "
                "FROM user_reminder_schedules s "
                "JOIN user_reminder_texts t ON t.id = s.text_id "
                "WHERE t.actor_id = ? AND t.service_id = ? "
                "ORDER BY t.task, s.origin, s.reminder_days DESC, "
                "s.reminder_time, s.id",
                (actor_id, service_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def add_schedule(
        self,
        text_id: int,
        days: int,
        time: str,
        *,
        origin: str = "admin",
        body: str | None = None,
        enabled: bool = True,
    ) -> dict:
        _validate_positive_id(text_id, "text_id")
        self._validate_user_schedule(days, time)
        if origin not in {"admin", "user"}:
            raise ValueError("Некорректный вид напоминания")
        body = self._validated_user_body(body)
        with self._connection() as connection:
            text = connection.execute(
                "SELECT actor_id, service_id FROM user_reminder_texts "
                "WHERE id = ?",
                (text_id,),
            ).fetchone()
            if text is None:
                raise ValueError("Текст личного уведомления не найден")
            if origin == "user":
                self._ensure_user_schedule_limit(
                    connection, text["actor_id"], text["service_id"]
                )
            if enabled:
                self._ensure_unique_enabled_rule(connection, text_id, days, time)
            cursor = connection.execute(
                "INSERT INTO user_reminder_schedules "
                "(text_id, reminder_days, reminder_time, enabled, origin, body) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (text_id, days, time, int(enabled), origin, body),
            )
            schedule_id = cursor.lastrowid
            row = connection.execute(
                f"SELECT {self._SCHEDULE_COLUMNS} "
                "FROM user_reminder_schedules WHERE id = ?",
                (schedule_id,),
            ).fetchone()
        return dict(row)

    @staticmethod
    def _validated_user_body(body: str | None) -> str | None:
        if body is None:
            return None
        if not isinstance(body, str) or not body.strip():
            raise ValueError("Текст уведомления не может быть пустым")
        if len(body.encode("utf-16-le")) // 2 > USER_REMINDER_BODY_LIMIT:
            # Запас под заголовок и подставленные поля: иначе сообщение не
            # уйдёт из-за лимита Telegram.
            raise ValueError(
                f"Текст напоминания — не длиннее {USER_REMINDER_BODY_LIMIT} "
                "символов."
            )
        validate_notification_template(
            body, PERSONAL_TEMPLATE_FIELDS, "Текст личного напоминания"
        )
        return body.strip()

    @staticmethod
    def _ensure_unique_enabled_rule(
        connection: sqlite3.Connection, text_id: int, days: int, time: str,
        excluding_id: int | None = None,
    ) -> None:
        """Два включённых напоминания задачи на одно время — два одинаковых
        сообщения; такое не сохраняется."""
        duplicate = connection.execute(
            "SELECT 1 FROM user_reminder_schedules WHERE text_id = ? "
            "AND reminder_days = ? AND reminder_time = ? AND enabled = 1 "
            "AND id IS NOT ?",
            (text_id, days, time, excluding_id),
        ).fetchone()
        if duplicate is not None:
            raise ValueError(
                "На это время у задачи уже есть включённое напоминание. "
                "Выберите другое время."
            )

    @staticmethod
    def _ensure_user_schedule_limit(
        connection: sqlite3.Connection, actor_id: int, service_id: str
    ) -> None:
        # Считаются свои напоминания: напоминания админа бот создаёт сам
        # (по одному на задачу).
        count = connection.execute(
            "SELECT COUNT(*) FROM user_reminder_schedules s "
            "JOIN user_reminder_texts t ON t.id = s.text_id "
            "WHERE t.actor_id = ? AND t.service_id = ? AND s.origin = 'user'",
            (actor_id, service_id),
        ).fetchone()[0]
        if count >= USER_REMINDERS_PER_SERVICE:
            raise ValueError(
                f"В одном служении можно не больше "
                f"{USER_REMINDERS_PER_SERVICE} личных напоминаний."
            )

    def update_schedule(
        self,
        schedule_id: int,
        days: int | None = None,
        time: str | None = None,
        enabled: bool | None = None,
        body=_UNSET,
    ) -> None:
        """body — свой текст напоминания (None — текст админа)."""
        _validate_positive_id(schedule_id, "schedule_id")
        if body is not _UNSET:
            body = self._validated_user_body(body)
        with self._connection() as connection:
            row = connection.execute(
                "SELECT text_id, reminder_days, reminder_time, enabled, body "
                "FROM user_reminder_schedules WHERE id = ?",
                (schedule_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Правило личного расписания не найдено")
            new_days = row["reminder_days"] if days is None else days
            new_time = row["reminder_time"] if time is None else time
            if enabled is not None and not isinstance(enabled, bool):
                raise ValueError("enabled должен быть bool")
            new_enabled = (
                bool(row["enabled"]) if enabled is None else enabled
            )
            self._validate_user_schedule(new_days, new_time)
            if new_enabled and (
                not row["enabled"]
                or (new_days, new_time)
                != (row["reminder_days"], row["reminder_time"])
            ):
                self._ensure_unique_enabled_rule(
                    connection, row["text_id"], new_days, new_time,
                    excluding_id=schedule_id,
                )
            if (
                new_days != row["reminder_days"]
                or new_time != row["reminder_time"]
            ):
                connection.execute(
                    "DELETE FROM user_reminder_deliveries "
                    "WHERE schedule_id = ?",
                    (schedule_id,),
                )
            connection.execute(
                "UPDATE user_reminder_schedules "
                "SET reminder_days = ?, reminder_time = ?, enabled = ?, "
                "body = ? WHERE id = ?",
                (
                    new_days, new_time, int(new_enabled),
                    row["body"] if body is _UNSET else body, schedule_id,
                ),
            )

    def delete_schedule(self, schedule_id: int) -> None:
        _validate_positive_id(schedule_id, "schedule_id")
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM user_reminder_schedules WHERE id = ?",
                (schedule_id,),
            )

    def set_user_service_schedule(
        self,
        actor_id: int,
        service_id: str,
        tasks: list[str],
        days: int,
        time: str,
    ) -> None:
        """Give each listed task exactly one enabled rule with this timing.

        An existing rule is updated in place so its delivery records keep
        preventing a repeated reminder for an event that was already sent.
        """
        _validate_positive_id(actor_id, "actor_id")
        self._validate_user_schedule(days, time)
        tasks = sorted({task.strip() for task in tasks if task.strip()})
        if not tasks:
            raise ValueError("Нет задач для личного напоминания")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service(connection, service_id)
            for task in tasks:
                text_id = self._ensure_personal_rule(connection, actor_id, service_id, task)
                # Только напоминания с текстом админа: свои не меняются.
                schedule_ids = [
                    row["id"]
                    for row in connection.execute(
                        "SELECT id FROM user_reminder_schedules "
                        "WHERE text_id = ? AND origin = 'admin' ORDER BY id",
                        (text_id,),
                    ).fetchall()
                ]
                if schedule_ids:
                    connection.execute(
                        "UPDATE user_reminder_schedules SET reminder_days = ?, "
                        "reminder_time = ?, enabled = 1 WHERE id = ?",
                        (days, time, schedule_ids[0]),
                    )
                    # Отправки удаляемых правил переносятся на оставшееся,
                    # чтобы уже напомненное событие не пришло повторно.
                    connection.executemany(
                        "INSERT OR IGNORE INTO user_reminder_deliveries "
                        "(schedule_id, event_date, delivered_at) "
                        "SELECT ?, event_date, delivered_at "
                        "FROM user_reminder_deliveries WHERE schedule_id = ?",
                        [
                            (schedule_ids[0], schedule_id)
                            for schedule_id in schedule_ids[1:]
                        ],
                    )
                    connection.executemany(
                        "DELETE FROM user_reminder_schedules WHERE id = ?",
                        [(schedule_id,) for schedule_id in schedule_ids[1:]],
                    )
                else:
                    connection.execute(
                        "INSERT INTO user_reminder_schedules "
                        "(text_id, reminder_days, reminder_time) "
                        "VALUES (?, ?, ?)",
                        (text_id, days, time),
                    )

    @staticmethod
    def _validate_user_schedule(days: int, time: str) -> None:
        if isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= 6:
            raise ValueError("Дни до события должны быть от 0 до 6")
        if not isinstance(time, str) or not re.fullmatch(
            r"(?:[01]\d|2[0-3]):[0-5]\d", time
        ):
            raise ValueError("Время должно быть в формате HH:MM")

    def list_enabled_user_reminder_schedules(
        self, actor_id: int | None = None
    ) -> list[dict]:
        if actor_id is not None:
            _validate_positive_id(actor_id, "actor_id")
        query = """
            SELECT schedules.id AS schedule_id, schedules.text_id,
                   schedules.reminder_days, schedules.reminder_time,
                   texts.actor_id, texts.service_id, texts.task,
                   schedules.body AS body, schedules.origin,
                   services.name AS service_name,
                   services.enabled AS service_enabled,
                   preferences.enabled AS notifications_enabled
            FROM user_reminder_schedules AS schedules
            JOIN user_reminder_texts AS texts ON texts.id = schedules.text_id
            JOIN services ON services.id = texts.service_id
            JOIN user_notification_prefs AS preferences
              ON preferences.service_id = texts.service_id
             AND preferences.actor_id = texts.actor_id
            WHERE schedules.enabled = 1
              AND preferences.enabled = 1
              AND services.enabled = 1
        """
        parameters: tuple = ()
        if actor_id is not None:
            query += " AND texts.actor_id = ?"
            parameters = (actor_id,)
        with self._connection() as connection:
            from .task_reuse import current_issue_sql

            migrated = member_key_migration.installed(connection)
            if migrated:
                query = query.replace("SELECT schedules.id", "SELECT texts.issue_id, schedules.id")
                query += " AND texts.issue_id=" + current_issue_sql("texts.service_id", "texts.task")
            query += " ORDER BY schedules.id"
            rows = connection.execute(query, parameters).fetchall()
            result = []
            key = "issue_id" if migrated else "task"
            for row in rows:
                contact = connection.execute(
                    "SELECT name, username, task FROM responsible_contacts "
                    f"WHERE service_id=? AND {key}=? AND telegram_id=?",
                    (row["service_id"], row[key], row["actor_id"]),
                ).fetchone()
                if contact is None or contact["task"] != row["task"]:
                    continue
                result.append({**dict(row), "name": contact["name"], "username": contact["username"]})
        return result

    def set_service_member_short_name(
        self, actor_id: int, service_id: str, name: str, short_name: str,
        *, connection: sqlite3.Connection | None = None, expected_membership=...,
    ) -> None:
        _validate_positive_id(actor_id, "actor_id")
        if not isinstance(short_name, str):
            raise ValueError("Короткое имя должно быть текстом.")
        if not short_name.isprintable():
            raise ValueError("Короткое имя должно быть одной строкой без управляющих символов.")
        short_name = short_name.strip()
        if len(short_name) > SHORT_NAME_LIMIT:
            raise ValueError(f"Короткое имя — не более {SHORT_NAME_LIMIT} символов.")
        with self._member_edit(connection, immediate=True) as connection:
            self._require_service_editor(connection, actor_id, service_id)
            registry_relations.check_card(connection, service_id, name, expected_membership)
            exists = connection.execute(
                "SELECT 1 FROM service_members WHERE service_id = ? AND name = ? "
                "UNION ALL SELECT 1 FROM responsible_contacts "
                "WHERE service_id = ? AND name = ? LIMIT 1",
                (service_id, name, service_id, name),
            ).fetchone()
            if exists is None:
                raise ValueError("Человека больше нет в составе или привязках.")
            member_key_migration.set_alias(connection, service_id, name, short_name)
            self._audit(
                connection, actor_id, "service_member_short_name", service_id,
                {"name": name, "short_name": short_name},
            )

    def service_display_names(self, service_id: str, *, connection=None) -> dict[str, str]:
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            rows = connection.execute(
                f"SELECT name, short_name FROM {member_key_migration.alias_source(connection)} WHERE service_id = ?",
                (service_id,),
            ).fetchall()
        return {row["name"]: row["short_name"] for row in rows}

    @staticmethod
    def _personal_schedule_rows(connection, *, service_id=None, schedule_id=None):
        """Use the same issue and contact for queued jobs, forecasts and task settings."""
        from .task_reuse import current_issue_sql

        migrated = member_key_migration.installed(connection)
        aliases = member_key_migration.alias_source(connection) if migrated else "service_display_names"
        issue_column = "t.issue_id," if migrated else ""
        same_issue = "AND c.issue_id=t.issue_id" if migrated else ""
        current = "AND t.issue_id=" + current_issue_sql("t.service_id", "t.task") if migrated else ""
        same_member = """
            AND EXISTS (SELECT 1 FROM memberships m JOIN user_accounts u USING(user_id)
                        WHERE m.membership_id=d.membership_id AND m.service_id=d.service_id
                          AND u.provider='telegram' AND u.valid_to IS NULL
                          AND u.external_id=CAST(c.telegram_id AS TEXT))
        """ if migrated else ""
        scope, value = ("s.id", schedule_id) if schedule_id is not None else ("t.service_id", service_id)
        rows = connection.execute(f"""
            SELECT s.id AS schedule_id, s.text_id, s.reminder_days, s.reminder_time,
                   t.actor_id, t.service_id, t.task, {issue_column}
                   s.body, s.origin, services.name AS service_name, services.enabled AS service_enabled,
                   p.enabled AS notifications_enabled, s.enabled AS schedule_enabled,
                   c.name, COALESCE(c.username, '') AS username, d.short_name
            FROM user_reminder_schedules s
            JOIN user_reminder_texts t ON t.id=s.text_id
            JOIN services ON services.id=t.service_id
            LEFT JOIN user_notification_prefs p ON p.service_id=t.service_id AND p.actor_id=t.actor_id
            LEFT JOIN responsible_contacts c ON c.service_id=t.service_id AND c.telegram_id=t.actor_id
                AND c.task=t.task {same_issue}
            LEFT JOIN {aliases} d ON d.service_id=c.service_id AND d.name=c.name {same_member}
            WHERE {scope}=? {current}
            ORDER BY s.id
        """, (value,))
        return [{**dict(row), "notifications_enabled": bool(row["notifications_enabled"])} for row in rows]

    def list_service_user_reminder_schedules(
        self, actor_id: int, service_id: str, *, connection=None) -> list[dict]:
        """All current rules, including disabled ones and rules without a contact."""
        _validate_positive_id(actor_id, "actor_id")
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            self._require_service_editor(connection, actor_id, service_id)
            return self._personal_schedule_rows(connection, service_id=service_id)

    def get_personal_reminder_forecast_state(
        self, actor_id: int, service_id: str, first: date, last: date,
    ) -> tuple[
        set[tuple[int, str]], dict[tuple[str, str, int], str], set[int],
    ]:
        """Read deliveries, answers and enabled recipients in bulk."""
        _validate_positive_id(actor_id, "actor_id")
        if last < first:
            raise ValueError("Конец периода не может быть раньше начала.")
        parameters = (service_id, first.isoformat(), last.isoformat())
        with self._connection() as connection:
            connection.execute("BEGIN")
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            deliveries = connection.execute(
                "SELECT d.schedule_id, d.event_date "
                "FROM user_reminder_deliveries d "
                "JOIN user_reminder_schedules s ON s.id = d.schedule_id "
                "JOIN user_reminder_texts t ON t.id = s.text_id "
                "WHERE t.service_id = ? AND d.event_date BETWEEN ? AND ?",
                parameters,
            ).fetchall()
            confirmations = self._confirmation_statuses(connection, *parameters)
            preferences = connection.execute(
                "SELECT actor_id FROM user_notification_prefs "
                "WHERE service_id = ? AND enabled = 1",
                (service_id,),
            ).fetchall()
        return (
            {(row["schedule_id"], row["event_date"]) for row in deliveries},
            confirmations,
            {row["actor_id"] for row in preferences},
        )

    def get_user_reminder_schedule(self, schedule_id: int) -> dict | None:
        _validate_positive_id(schedule_id, "schedule_id")
        with self._connection() as connection:
            rows = self._personal_schedule_rows(connection, schedule_id=schedule_id)
        return rows[0] if len(rows) == 1 else None

    def is_user_reminder_delivered(
        self, schedule_id: int, event_date: str
    ) -> bool:
        _validate_positive_id(schedule_id, "schedule_id")
        with self._connection() as connection:
            return connection.execute(
                "SELECT 1 FROM user_reminder_deliveries "
                "WHERE schedule_id = ? AND event_date = ?",
                (schedule_id, event_date),
            ).fetchone() is not None

    def mark_user_reminder_delivered(
        self, schedule_id: int, event_date: str
    ) -> None:
        _validate_positive_id(schedule_id, "schedule_id")
        with self._connection() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO user_reminder_deliveries "
                "(schedule_id, event_date, delivered_at) VALUES (?, ?, ?)",
                (schedule_id, event_date, _utc_now()),
            )

    def resolve_text_for_user(
        self,
        actor_id: int,
        service_id: str,
        task: str,
        personal_templates: dict[str, str] | None = None,
        body: str | None = None,
    ) -> str:
        """body — свой текст напоминания; иначе текст админа задачи."""
        if body:
            return body
        user_text = self.get_user_text(actor_id, service_id, task)
        if user_text is not None and user_text["body"] is not None:
            return user_text["body"]
        if personal_templates and personal_templates.get(task):
            return personal_templates[task]
        # Служение, задача и дата — уже в заголовке напоминания.
        return "{name}, напоминаем о вашем служении."

    def get_responsible_contact(
        self, service_id: str, task: str, name: str
    ) -> dict | None:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT telegram_id, username FROM responsible_contacts "
                "WHERE service_id = ? AND task = ? AND name = ? LIMIT 2",
                (service_id, task.strip(), name.strip()),
            ).fetchall()
        return dict(rows[0]) if len(rows) == 1 else None

    def _confirmed_contact_owner(self, db, service, task, name, account, event_date):
        from .task_reuse import stale_contact

        if stale_contact(db, service, task, account):
            return False
        if event_date and (task, name, account) in self._conflicting_contacts(db, service, event_date):
            return False
        try:
            self._require_unambiguous_contact(db, service, name)
        except ValueError:
            if not event_date:
                return False
            # A bare historic label can currently be an alias of one
            # namesake. Only a frozen key or explicit replacement proves ownership.
            assigned = self.effective_assignments(
                service, event_date, connection=db, keyed=True, resolve_aliases=False,
            )
            return any(
                p["telegram_id"] == account and p["key"] in assigned.get(task, ())
                for p in self.readiness_people(service, connection=db)
            )
        return True

    def contact_name_among(
        self, service_id: str, task: str, names, telegram_id: int, *, event_date=None
    ) -> str | None:
        """Под каким из этих имён telegram_id привязан к задаче (или None)."""
        names = [name.strip() for name in names if name and name.strip()]
        if not names:
            return None
        marks = ", ".join("?" for _ in names)
        with self._connection() as connection:
            row = connection.execute(
                "SELECT name FROM responsible_contacts WHERE service_id = ? "
                f"AND task = ? AND telegram_id = ? AND name IN ({marks}) "
                "ORDER BY updated_at DESC LIMIT 1",
                (service_id, task.strip(), telegram_id, *names),
            ).fetchone()
            if row and self._confirmed_contact_owner(
                connection, service_id, task.strip(), row["name"], telegram_id, event_date,
            ):
                return row["name"]
        return None

    def list_responsible_contacts(
        self, actor_id: int, service_id: str
    ) -> list[dict]:
        _validate_positive_id(actor_id, "actor_id")
        with self._connection() as connection:
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            rows = connection.execute(
                "SELECT c.task, c.name, c.telegram_id, c.username, d.short_name "
                f"FROM responsible_contacts c LEFT JOIN {member_key_migration.alias_source(connection)} d "
                "ON d.service_id = c.service_id AND d.name = c.name "
                "WHERE c.service_id = ? ORDER BY c.task, c.name",
                (service_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_service_admins(self, service_id: str) -> list[int]:
        with self._connection() as connection:
            self._require_service(connection, service_id)
            rows = connection.execute(
                "SELECT telegram_id FROM service_admins "
                "WHERE service_id = ? ORDER BY telegram_id",
                (service_id,),
            ).fetchall()
        return [row["telegram_id"] for row in rows]

    def list_admin_ids(self) -> dict[int, bool]:
        """Return every administrator Telegram ID mapped to super-admin status."""
        with self._connection() as connection:
            service_admins = connection.execute(
                "SELECT DISTINCT telegram_id FROM service_admins"
            ).fetchall()
            super_admins = connection.execute(
                "SELECT telegram_id FROM super_admins"
            ).fetchall()
        admins = {row["telegram_id"]: False for row in service_admins}
        admins.update({row["telegram_id"]: True for row in super_admins})
        return admins

    def list_service_admin_details(self, service_id: str) -> list[dict]:
        with self._connection() as connection:
            self._require_service(connection, service_id)
            rows = connection.execute(
                "SELECT telegram_id, username FROM service_admins "
                "WHERE service_id = ? ORDER BY telegram_id",
                (service_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def service_admin_display_names(self, service_id: str) -> dict[int, str]:
        with self._connection() as connection:
            self._require_service(connection, service_id)
            rows = connection.execute(
                "SELECT telegram_id, display_name FROM service_admins "
                "WHERE service_id = ?",
                (service_id,),
            ).fetchall()
        return {row["telegram_id"]: row["display_name"] for row in rows}

    def set_service_admin_display_name(
        self, actor_id: int, service_id: str, telegram_id: int, name: str,
    ) -> None:
        _validate_positive_id(telegram_id, "telegram_id")
        name = " ".join(name.split())
        if not name or len(name) > 100 or "\x00" in name:
            raise ValueError("Введите имя длиной от 1 до 100 символов.")
        with self._connection() as connection:
            self._require_super_admin(connection, actor_id)
            self._require_service(connection, service_id)
            cursor = connection.execute(
                "UPDATE service_admins SET display_name = ? "
                "WHERE service_id = ? AND telegram_id = ?",
                (name, service_id, telegram_id),
            )
            if not cursor.rowcount:
                raise ValueError("Администратор больше не назначен.")
            self._audit(
                connection, actor_id, "service_admin_name_changed", service_id,
                {"telegram_id": telegram_id},
            )

    # --- Опрос готовности (этап 5) ---

    READINESS_DEFAULTS = {
        "enabled": False,
        "start_time": "10:00",
        "duration_days": 3,
        "deadline_time": "20:00",
        "remind_days": 1,
        "intro_template": None,
        "reminder_template": None,
        "closed_template": None,
        "chat_reminder_template": None,
        "question_template": None,
        "plan_title_template": None,
        "plan_common_template": "",
        "plan_update_template": None,
        "phrases": {},
        "month_min": 0,
        "month_max": None,
        "people_needed": 1,
        "people_max": None,
        "day_from": 0,
        "day_to": 0,
        "reverse_poll": False,
        "dates_only": False,
        "hide_poll_task_names": False,
        "allocation_priority": 1,
    }

    def get_readiness_settings(self, service_id: str, *, connection=None) -> dict:
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            row = connection.execute(
                "SELECT enabled, start_time, duration_days, deadline_time, "
                "remind_days, enabled_at, intro_template, reminder_template, "
                "closed_template, chat_reminder_template, question_template, "
                "plan_title_template, plan_common_template, plan_update_template, phrases_json, "
                "month_min, month_max, "
                "people_needed, people_max, day_from, day_to, reverse_poll, dates_only, "
                "allocation_priority, hide_poll_task_names "
                "FROM readiness_settings WHERE service_id = ?",
                (service_id,),
            ).fetchone()
        if row is None:
            return {
                **self.READINESS_DEFAULTS, "phrases": {}, "enabled_at": None,
            }
        settings = {
            **dict(row), "enabled": bool(row["enabled"]),
            "reverse_poll": bool(row["reverse_poll"]),
            "dates_only": bool(row["dates_only"]),
            "hide_poll_task_names": bool(row["hide_poll_task_names"]),
        }
        settings["phrases"] = json.loads(settings.pop("phrases_json") or "{}")
        return settings

    @staticmethod
    def validate_readiness_texts(new: dict) -> None:
        """Apply the same rules to a preview and a saved template."""
        for name, text in new["phrases"].items():
            if name not in READINESS_PHRASES:
                raise ValueError(f"Неизвестная фраза: {name}.")
            _, fields, limit, label = READINESS_PHRASES[name]
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"{label}: не может быть пустым.")
            if len(text) > limit or "\n" in text:
                raise ValueError(
                    f"{label}: одной строкой, не больше {limit} символов."
                )
            if fields:
                validate_notification_template(text, fields, label)
            elif "\x00" in text:
                raise ValueError(f"{label}: текст содержит недопустимые символы.")
        for key, _, fields, limit, label in READINESS_TEMPLATES.values():
            value = new[key]
            if value is None:
                continue
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{label} не может быть пустым.")
            if len(value) > limit:
                raise ValueError(f"{label}: не больше {limit} символов.")
            validate_notification_template(value, fields, label)

    def set_readiness_phrase(
        self, actor_id: int, service_id: str, name: str, text: str | None,
    ) -> dict:
        """Своя короткая фраза (None — встроенная)."""
        if name not in READINESS_PHRASES:
            raise ValueError(f"Неизвестная фраза: {name}.")
        phrases = dict(self.get_readiness_settings(service_id)["phrases"])
        phrases[name] = text
        return self.set_readiness_settings(
            actor_id, service_id, phrases=phrases
        )

    def set_readiness_settings(
        self, actor_id: int, service_id: str, *, connection=None, **changes
    ) -> dict:
        _validate_positive_id(actor_id, "actor_id")
        unknown = set(changes) - set(self.READINESS_DEFAULTS)
        if unknown:
            raise ValueError(f"Неизвестные настройки: {', '.join(sorted(unknown))}")
        current = self.get_readiness_settings(service_id, connection=connection)
        new = {**current, **changes}
        if "plan_common_template" in changes:
            from .schedule_plan import validate_common_template
            new["plan_common_template"] = validate_common_template(changes["plan_common_template"])
        if not isinstance(new["enabled"], bool):
            raise ValueError("enabled должен быть логическим значением")
        if not isinstance(new["reverse_poll"], bool):
            raise ValueError("reverse_poll должен быть логическим значением")
        if not isinstance(new["dates_only"], bool):
            raise ValueError("dates_only должен быть логическим значением")
        if not isinstance(new["hide_poll_task_names"], bool):
            raise ValueError("hide_poll_task_names должен быть логическим значением")
        if (
            isinstance(new["allocation_priority"], bool)
            or not isinstance(new["allocation_priority"], int)
            or new["allocation_priority"] not in {1, 2}
        ):
            raise ValueError("Приоритет распределения должен быть 1 или 2.")
        for key in ("start_time", "deadline_time"):
            if not isinstance(new[key], str) or not re.fullmatch(
                r"(?:[01]\d|2[0-3]):[0-5]\d", new[key]
            ):
                raise ValueError("Время должно быть в формате HH:MM.")
        for key, low, high in (("duration_days", 1, 6), ("remind_days", 0, 5)):
            value = new[key]
            if isinstance(value, bool) or not isinstance(value, int) or not (
                low <= value <= high
            ):
                raise ValueError(f"Значение должно быть от {low} до {high}.")
        if new["remind_days"] >= new["duration_days"]:
            new["remind_days"] = new["duration_days"] - 1
        low, high = new["people_needed"], new["people_max"]
        if (
            isinstance(low, bool) or not isinstance(low, int)
            or not 1 <= low <= 5
            or high is not None and (
                isinstance(high, bool) or not isinstance(high, int)
                or not low <= high <= 6
            )
        ):
            raise ValueError("Нужно людей: от 1 до 5, максимум — до 6.")
        if high == low:
            new["people_max"] = None
        day_from, day_to = new["day_from"], new["day_to"]
        if (
            any(isinstance(value, bool) or not isinstance(value, int)
                for value in (day_from, day_to))
            or not -6 <= day_from <= 0 <= day_to <= 6
        ):
            raise ValueError("Дни служения: от вс −6 до вс +6, включая вс.")
        _validate_month_limit(new["month_min"], new["month_max"])
        if not isinstance(new["phrases"], dict):
            raise ValueError("Фразы — словарь.")
        new["phrases"] = {
            name: text for name, text in new["phrases"].items()
            if text is not None
        }
        self.validate_readiness_texts(new)
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            now = _utc_now()
            # Когда включён автозапуск: «не запущен вовремя» — только если
            # автозапуск был включён до времени запуска.
            if new["enabled"] and not current["enabled"]:
                new["enabled_at"] = now
            connection.execute(
                "INSERT INTO readiness_settings (service_id, enabled, "
                "start_time, duration_days, deadline_time, remind_days, "
                "enabled_at, intro_template, reminder_template, "
                "closed_template, chat_reminder_template, question_template, "
                "plan_title_template, plan_update_template, phrases_json, "
                "month_min, month_max, "
                "people_needed, people_max, day_from, day_to, reverse_poll, dates_only, "
                "allocation_priority, hide_poll_task_names, "
                "updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(service_id) DO UPDATE SET "
                "enabled = excluded.enabled, start_time = excluded.start_time, "
                "duration_days = excluded.duration_days, "
                "deadline_time = excluded.deadline_time, "
                "remind_days = excluded.remind_days, "
                "enabled_at = excluded.enabled_at, "
                "intro_template = excluded.intro_template, "
                "reminder_template = excluded.reminder_template, "
                "closed_template = excluded.closed_template, "
                "chat_reminder_template = excluded.chat_reminder_template, "
                "question_template = excluded.question_template, "
                "plan_title_template = excluded.plan_title_template, "
                "plan_update_template = excluded.plan_update_template, "
                "phrases_json = excluded.phrases_json, "
                "month_min = excluded.month_min, "
                "month_max = excluded.month_max, "
                "people_needed = excluded.people_needed, "
                "people_max = excluded.people_max, "
                "day_from = excluded.day_from, day_to = excluded.day_to, "
                "reverse_poll = excluded.reverse_poll, "
                "dates_only = excluded.dates_only, "
                "allocation_priority = excluded.allocation_priority, "
                "hide_poll_task_names = excluded.hide_poll_task_names, "
                "updated_at = excluded.updated_at",
                (
                    service_id, int(new["enabled"]), new["start_time"],
                    new["duration_days"], new["deadline_time"],
                    new["remind_days"], new["enabled_at"],
                    new["intro_template"], new["reminder_template"],
                    new["closed_template"], new["chat_reminder_template"],
                    new["question_template"], new["plan_title_template"],
                    new["plan_update_template"],
                    json.dumps(new["phrases"], ensure_ascii=False),
                    new["month_min"], new["month_max"],
                    new["people_needed"], new["people_max"],
                    new["day_from"], new["day_to"],
                    int(new["reverse_poll"]), int(new["dates_only"]),
                    new["allocation_priority"], int(new["hide_poll_task_names"]), now,
                ),
            )
            if "plan_common_template" in changes:
                connection.execute(
                    "UPDATE readiness_settings SET plan_common_template=? WHERE service_id=?",
                    (new["plan_common_template"], service_id),
                )
            if (new["day_from"], new["day_to"]) != (
                current["day_from"], current["day_to"]
            ):
                plans = connection.execute(
                    "SELECT month, tasks_json FROM schedule_plans "
                    "WHERE service_id = ? AND month >= ?",
                    (service_id, _current_month()),
                ).fetchall()
                for plan in plans:
                    tasks = json.loads(plan["tasks_json"])
                    for task in tasks:
                        saved_window = task.get("window") or task.get(
                            "window_backup"
                        )
                        if len(tasks) == 1 and task.get("day") is None:
                            saved_window = saved_window or [
                                new["day_from"], new["day_to"],
                            ]
                        if saved_window is not None:
                            if (new["day_from"], new["day_to"]) == (0, 0):
                                task.pop("window", None)
                                task["window_backup"] = saved_window
                            else:
                                task["window"] = [
                                    new["day_from"], new["day_to"]
                                ]
                                task.pop("window_backup", None)
                        if new["day_from"]:
                            task["default_day"] = new["day_from"]
                        else:
                            task.pop("default_day", None)
                    connection.execute(
                        "UPDATE schedule_plans SET tasks_json = ?, updated_at = ? "
                        "WHERE service_id = ? AND month = ?",
                        (json.dumps(tasks, ensure_ascii=False), now,
                         service_id, plan["month"]),
                    )
                self._mark_days_changed(connection, service_id)
            self._audit(
                connection, actor_id, "readiness_settings_updated", service_id,
                changes,
            )
        return new

    @staticmethod
    def _has_identity_projection(connection) -> bool:
        # Forecasts use a plain read-only SQLite connection. Check its own
        # snapshot without opening another connection or starting a migration.
        return getattr(connection, "projected", False) or connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='identity_projection'"
        ).fetchone() is not None

    def readiness_people(self, service_id: str, *, connection=None, include_membership_ids=False) -> list[dict]:
        """Опрашиваемые: состав («Списки» и добавленные в боте) и привязки
        к задачам. Задачи — только включённые; без задач человек в
        распределении не участвует."""
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            enabled = {
                row["name"]
                for row in connection.execute(
                    "SELECT name FROM service_tasks "
                    "WHERE service_id = ? AND enabled = 1",
                    (service_id,),
                )
            }
            # Служение без задач — одна задача с его названием: в ней все.
            implicit = None
            if connection.execute(
                "SELECT 1 FROM service_tasks WHERE service_id = ? LIMIT 1",
                (service_id,),
            ).fetchone() is None:
                row = connection.execute(
                    "SELECT name FROM services WHERE id = ?", (service_id,)
                ).fetchone()
                implicit = row["name"] if row else None
            relational = registry_relations.ready(connection)
            roles = registry_relations.roster_tasks(connection, service_id) if relational else None
            member_column = "membership_id" if relational else "NULL AS membership_id"
            members = connection.execute(
                f"SELECT {member_column}, name, telegram_id, username, tasks_json, in_list, "
                "source, day_offset, month_min, month_max, week_tasks_json "
                "FROM service_members WHERE service_id = ? "
                "ORDER BY in_list DESC, rowid",
                (service_id,),
            ).fetchall()
            contacts = connection.execute(
                "SELECT task, name, telegram_id, username "
                "FROM responsible_contacts WHERE service_id = ? "
                "ORDER BY task, name",
                (service_id,),
            ).fetchall()
            from .personal_delivery import delivery_chains
            projected = self._has_identity_projection(connection)
            chains = delivery_chains(connection) if projected else {}
            display_names = self.service_display_names(service_id, connection=connection)
        # Человек — Telegram ID, а у непривязанного — имя: два аккаунта с
        # одинаковым именем остаются разными людьми.
        people: list[dict] = []
        by_id: dict[int, dict] = {}
        by_name: dict[str, dict] = {}
        for row in members:
            person = {
                "name": row["name"],
                "telegram_id": row["telegram_id"],
                "username": row["username"] or "",
                "tasks": set(roles[row["membership_id"]]) if relational else {
                    task for task in json.loads(row["tasks_json"])
                    if task in enabled
                },
                # В составе: в «Списках» или добавлен в боте (пропавший из
                # «Списков» — нет).
                "active": bool(row["in_list"]) or row["source"] != "excel",
                "day_offset": row["day_offset"],
                "month_limit": _member_limit(row),
                "week_tasks": _week_tasks(row),
            }
            if include_membership_ids and relational and not row["telegram_id"]:
                person["membership_id"] = row["membership_id"]
            if row["telegram_id"] in by_id:
                by_id[row["telegram_id"]]["tasks"] |= person["tasks"]
                by_id[row["telegram_id"]]["active"] |= person["active"]
                # Личный день и лимит — с любой строки этого человека.
                for field in ("day_offset", "month_limit", "week_tasks"):
                    if by_id[row["telegram_id"]][field] is None:
                        by_id[row["telegram_id"]][field] = person[field]
                continue
            people.append(person)
            if row["telegram_id"]:
                by_id[row["telegram_id"]] = person
            else:
                by_name.setdefault(row["name"], person)
        for row in contacts:
            person = by_id.get(row["telegram_id"])
            if person is None:
                # Once the catalog exists, an unbound roster entry and a
                # Telegram contact have distinct owners. A matching spelling
                # cannot grant the contact that person's tasks or limits.
                person = None if projected else by_name.pop(row["name"], None)
                if person is not None:
                    person["telegram_id"] = row["telegram_id"]
                else:
                    person = {
                        "name": row["name"],
                        "telegram_id": row["telegram_id"],
                        "username": "",
                        "tasks": set(),
                        "day_offset": None,
                        "month_limit": None,
                        "week_tasks": None,
                    }
                    people.append(person)
                by_id[row["telegram_id"]] = person
            if not person["username"]:
                person["username"] = row["username"] or ""
            if row["task"] in enabled:
                person["tasks"].add(row["task"])
        names = [person["name"] for person in people]
        result = []
        for person in people:
            chain = chains.get(person["telegram_id"])
            if chain:
                person["previous_telegram_ids"] = chain[1:]
            if person["name"] in display_names:
                person["short_name"] = display_names[person["name"]]
            # Ключ распределения уникален и при совпадении имён.
            key = person["name"]
            if names.count(key) > 1:
                key = f"{key} · {person['telegram_id'] or 'без Telegram'}"
            active = person.pop("active", True)
            if implicit:
                tasks = {implicit} if active else set()
            else:
                tasks = person["tasks"]
            # in_roster — в «Списках» или добавлен в боте (выбывший — нет).
            result.append({
                **person, "key": key, "tasks": sorted(tasks),
                "in_roster": active,
            })
        return result

    def get_nav_hints(self, telegram_id: int) -> list[int]:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT message_ids_json FROM nav_hints WHERE telegram_id = ?",
                (telegram_id,),
            ).fetchone()
        return json.loads(row["message_ids_json"]) if row else []

    def set_nav_hints(self, telegram_id: int, message_ids: list[int]) -> None:
        # Служебное состояние интерфейса — не повод для резервной копии.
        with self._connection(notify=False) as connection:
            if message_ids:
                connection.execute(
                    "INSERT INTO nav_hints (telegram_id, message_ids_json) "
                    "VALUES (?, ?) ON CONFLICT(telegram_id) DO UPDATE SET "
                    "message_ids_json = excluded.message_ids_json",
                    (telegram_id, json.dumps(list(message_ids))),
                )
            else:
                connection.execute(
                    "DELETE FROM nav_hints WHERE telegram_id = ?",
                    (telegram_id,),
                )

    def get_readiness_run(self, service_id: str, month: str, *, connection=None) -> dict | None:
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM readiness_runs WHERE service_id = ? AND month = ?",
                (service_id, month),
            ).fetchone()
        return self._readiness_run(row)

    def get_readiness_run_by_id(self, run_id: int) -> dict | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM readiness_runs WHERE id = ?", (run_id,)
            ).fetchone()
        return self._readiness_run(row)

    def get_readiness_run_by_poll(self, poll_id: str) -> dict | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM readiness_runs WHERE poll_id = ?", (poll_id,)
            ).fetchone()
        return self._readiness_run(row)

    def list_open_readiness_runs(self) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM readiness_runs WHERE status = 'open' "
                "AND month NOT LIKE '%#%' ORDER BY deadline, id"
            ).fetchall()
        return [self._readiness_run(row) for row in rows]

    @staticmethod
    def _readiness_run(row) -> dict | None:
        if row is None:
            return None
        result = {
            **dict(row), "dates": json.loads(row["dates_json"]),
            "options": json.loads(row["options_json"] or "[]"),
            "reverse_poll": bool(row["reverse_poll"]),
            "all_dates_option": bool(row["all_dates_option"]),
        }
        return result

    def create_readiness_run(
        self,
        service_id: str,
        month: str,
        *,
        status: str,
        dates: list[str] = (),
        options: list[dict] = (),
        reverse_poll: bool = False,
        all_dates_option: bool | None = None,
        poll_id: str | None = None,
        chat_id: int | None = None,
        message_id: int | None = None,
        intro_message_id: int | None = None,
        deadline: str | None = None,
    ) -> dict:
        """Опрос месяца; второй на тот же месяц — ValueError."""
        if status not in {"open", "skipped"}:
            raise ValueError("Неизвестный статус опроса")
        with self._connection() as connection:
            self._require_service(connection, service_id)
            try:
                cursor = connection.execute(
                    "INSERT INTO readiness_runs (service_id, month, status, "
                    "dates_json, options_json, reverse_poll, all_dates_option, "
                    "poll_id, chat_id, message_id, "
                    "intro_message_id, deadline, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        service_id, month, status, json.dumps(list(dates)),
                        json.dumps(list(options), ensure_ascii=False),
                        int(reverse_poll),
                        int(
                            reverse_poll if all_dates_option is None
                            else all_dates_option
                        ),
                        poll_id, chat_id, message_id, intro_message_id,
                        deadline, _utc_now(),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("Опрос на этот месяц уже есть.") from exc
            run_id = cursor.lastrowid
        return self.get_readiness_run_by_id(run_id)

    def delete_readiness_run(self, run_id: int) -> None:
        """Отмена пропуска месяца или перезапуск: опрос удаляется вместе
        с ответами и отметками напоминаний."""
        with self._connection() as connection:
            for table in ("readiness_answers", "readiness_reminders"):
                connection.execute(
                    f"DELETE FROM {table} WHERE run_id = ?", (run_id,)
                )
            connection.execute(
                "DELETE FROM readiness_runs WHERE id = ?", (run_id,)
            )

    def list_parked_readiness_runs(self) -> list[dict]:
        """Опросы, отложенные перезапуском (месяц «YYYY-MM#id»): бот
        прервался между отправкой нового опроса и удалением старого."""
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM readiness_runs WHERE month LIKE '%#%' ORDER BY id"
            ).fetchall()
        return [self._readiness_run(row) for row in rows]

    def attach_readiness_poll(
        self,
        run_id: int,
        *,
        poll_id: str,
        chat_id: int,
        message_id: int,
        intro_message_id: int | None,
        actor_id: int | None = None,
        archive_draft: bool = True,
        expected_plan: str | None = None,
    ) -> dict:
        """Опрос в чате отправлен — привязать его к записи месяца."""
        from . import draft_archive

        with self._connection(actor=actor_id, origin="poll_launch") as connection:
            connection.execute("BEGIN IMMEDIATE")
            run = connection.execute("SELECT * FROM readiness_runs WHERE id=?", (run_id,)).fetchone()
            if not run:
                raise ValueError("Опрос изменился. Откройте его заново.")
            if run["poll_id"] is not None:
                if (run["poll_id"], run["chat_id"], run["message_id"]) == (poll_id, chat_id, message_id):
                    return self._readiness_run(run)
                raise ValueError("Другой опрос уже запущен.")
            if run["status"] != "open" or "#" in run["month"]:
                raise ValueError("Опрос уже завершён или заменён.")
            if archive_draft:
                sid, month = run["service_id"], run["month"]
                if actor_id is not None:
                    self.require_active_service_editor(actor_id, sid, connection=connection)
                plan = self.get_schedule_plan(sid, month, connection=connection)
                if expected_plan is not None and self.schedule_plan_version(plan) != expected_plan:
                    raise StaleDraftRefresh("График изменился во время запуска опроса. Проверьте его заново.")
                if draft_archive.capture(connection, plan, actor_id, "poll", launch_id=run_id):
                    draft_archive.retire(connection, plan)
            connection.execute(
                "UPDATE readiness_runs SET poll_id = ?, chat_id = ?, "
                "message_id = ?, intro_message_id = ? WHERE id = ?",
                (poll_id, chat_id, message_id, intro_message_id, run_id),
            )
            return self.get_readiness_run(run["service_id"], run["month"], connection=connection)

    def move_readiness_run(self, run_id: int, month: str) -> None:
        """Переносит опрос под другой ключ месяца: при перезапуске старый
        откладывается, пока не отправлен новый (при сбое — возвращается)."""
        with self._connection() as connection:
            connection.execute(
                "UPDATE readiness_runs SET month = ? WHERE id = ?",
                (month, run_id),
            )

    def close_readiness_run(self, run_id: int, *, connection=None, skip_result=False) -> bool:
        """True — опрос закрыт этим вызовом (защита от двойного итога)."""
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            cursor = connection.execute(
                "UPDATE readiness_runs SET status = 'closed', closed_at = ?, "
                "result_sent = CASE WHEN ? THEN 1 ELSE result_sent END "
                "WHERE id = ? AND status = 'open'",
                (_utc_now(), skip_result, run_id),
            )
        return cursor.rowcount > 0

    def mark_readiness_run(self, run_id: int, **flags: bool) -> None:
        """poll_stopped / result_sent / closed_announced — шаги закрытия,
        которые удались."""
        for name in flags:
            if name not in {"poll_stopped", "result_sent", "closed_announced"}:
                raise ValueError(f"Неизвестный шаг: {name}")
        with self._connection(notify=False) as connection:
            for name, value in flags.items():
                connection.execute(
                    f"UPDATE readiness_runs SET {name} = ? WHERE id = ?",
                    (int(bool(value)), run_id),
                )

    def list_unfinished_readiness_runs(self) -> list[dict]:
        """Закрытые опросы, у которых не остановлен опрос или не дошёл итог."""
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM readiness_runs WHERE status = 'closed' "
                "AND month NOT LIKE '%#%' AND (poll_stopped = 0 "
                "OR result_sent = 0 OR closed_announced = 0) ORDER BY id"
            ).fetchall()
        return [self._readiness_run(row) for row in rows]

    @staticmethod
    def _schedule_plan(row) -> dict | None:
        if row is None:
            return None
        plan = dict(row)
        for name in ("dates", "tasks", "slots", "last_served"):
            plan[name] = json.loads(plan.pop(f"{name}_json"))
        approved = plan.pop("approved_json")
        plan["approved"] = json.loads(approved) if approved else None
        plan["days"] = json.loads(plan.pop("days_json") or "{}")
        served = plan.pop("served_offsets_json", None)
        plan["served_offsets"] = json.loads(served) if served else {}
        # Снимок есть (пусть и пустой — все по воскресеньям) или график
        # утверждён до появления снимка.
        plan["served_snapshot"] = served is not None
        approved_tasks = plan.pop("approved_tasks_json", None)
        plan["approved_tasks"] = (
            json.loads(approved_tasks) if approved_tasks else None
        )
        approved_days = plan.pop("approved_days_json")
        plan["approved_days"] = (
            json.loads(approved_days) if approved_days else {}
        )
        approved_slot_days = plan.pop("approved_slot_days_json", None)
        plan["approved_slot_days"] = (
            json.loads(approved_slot_days) if approved_slot_days else {}
        )
        approved_fixed_days = plan.pop("approved_fixed_days_json", None)
        plan["approved_fixed_days"] = (
            json.loads(approved_fixed_days) if approved_fixed_days else {}
        )
        plan["approval_warnings"] = json.loads(
            plan.pop("approval_warnings_json", None) or "[]"
        )
        plan["approved_one_off"] = json.loads(plan.pop("approved_one_off_json", None) or "[]")
        plan["approved_exceptions"] = json.loads(plan.pop("approved_exceptions_json", None) or "[]")
        owners = plan.pop("editor_owners_json", None)
        if owners is not None:
            plan["editor_owners"] = json.loads(owners)
        legacy_warnings = plan.pop("max_legacy_warnings_json", None)
        plan["max_legacy_warnings"] = json.loads(legacy_warnings) if legacy_warnings else None
        message_ids = plan.pop("message_ids_json", None)
        # Опубликован до шага 5б — известна только первая часть.
        plan["message_ids"] = (
            json.loads(message_ids) if message_ids
            else [plan["message_id"]] if plan.get("message_id") else []
        )
        additional = plan.pop("additional_publication_json", None)
        if additional is not None:
            plan["additional_publication"] = json.loads(additional)
        baseline = plan.pop("baseline_json", None)
        plan["baseline"] = json.loads(baseline) if baseline else None
        # Чат или тема служения сменились (/here) — опубликованный график
        # не там: его нужно опубликовать заново, даже без правок.
        service_chat = plan.pop("service_chat", None)
        service_thread = plan.pop("service_thread", None)
        plan["moved"] = bool(
            plan["approved"] is not None and plan["message_ids"]
            and service_chat is not None and (
                plan.get("chat_id") != service_chat
                or (plan_target_thread(plan) or None)
                != (service_thread or None)
            )
        )
        # Правки после утверждения ещё не опубликованы (порядок людей в
        # задаче не важен).
        def normal(slots):
            return None if slots is None else {
                day: {task: sorted(people) for task, people in tasks.items()}
                for day, tasks in slots.items()
            }

        def staffing(tasks):
            limits = {}
            for task in tasks:
                needed = task.get("needed", 1)
                limits[task["name"]] = (needed, task.get("max") or needed, task.get("skip_dates", []))
            return limits

        approved_tasks = plan["approved_tasks"]
        rules_changed = plan["approved"] is not None and (
            dependency_rules(plan["tasks"]) != dependency_rules(approved_tasks or [])
            or (approved_tasks is not None and staffing(plan["tasks"]) != staffing(approved_tasks))
        )
        # republish — после утверждения сменились дни служения (окно или
        # личный день): опубликованные даты устарели.
        plan["draft_changed"] = rules_changed or bool(
            plan.get("editor_draft") or plan.get("programme_draft_json") or plan.get("republish")
        ) or (
            normal(plan["approved"]) != normal(plan["slots"])
        ) or (
            plan["approved"] is not None
            and plan["approved_days"] != plan["days"]
        )
        plan["dirty"] = plan["draft_changed"] or bool(plan.get("publication_stale")) or plan["moved"]
        return plan

    def list_assignment_history(self, actor_id: int, service_id: str, month: str, *,
                                user_id: int | None = None, limit: int = 100) -> list[dict]:
        """Only recorded changes, scoped to the service at the time of this read."""
        if not 1 <= limit <= 500:
            raise ValueError("Недопустимый размер истории.")
        with self._connection(notify=False) as db:
            db.execute("BEGIN")
            self._require_service_editor(db, actor_id, service_id)
            if not db.projected:
                return []
            rows = db.execute(
                """SELECT c.change_id,c.operation_id,c.action,c.issue_id,c.previous_version_id,
                          c.version_id,v.kind,o.created_at,o.actor_user_id,o.origin,
                          b.user_id AS old_user_id,b.label AS old_label,b.starts_on AS old_start,
                          b.ends_on AS old_end,a.user_id AS new_user_id,a.label AS new_label,
                          a.starts_on AS new_start,a.ends_on AS new_end,
                          coalesce(a.task_name,b.task_name) AS task_name
                   FROM assignment_changes c JOIN plans p USING(plan_id,service_id)
                   JOIN plan_versions v ON v.version_id=c.version_id
                   JOIN identity_operations o ON o.operation_id=c.operation_id
                   LEFT JOIN assignments b ON b.assignment_id=c.before_id
                   LEFT JOIN assignments a ON a.assignment_id=c.after_id
                   WHERE c.service_id=? AND p.month=?
                     AND (? IS NULL OR b.user_id=? OR a.user_id=?)
                   ORDER BY c.change_id DESC LIMIT ?""",
                (service_id, month, user_id, user_id, user_id, limit),
            )
            return [dict(row) for row in rows]

    def get_schedule_plan(self, service_id: str, month: str, *, connection=None) -> dict | None:
        """График месяца: slots — дата → задача → ключи людей
        (`readiness_people`), approved — опубликованная копия."""
        if connection is None:
            with self._connection() as connection:
                return self.get_schedule_plan(service_id, month, connection=connection)
        row = connection.execute(
            "SELECT p.*, s.group_chat_id AS service_chat, "
            "s.group_thread_id AS service_thread "
            "FROM schedule_plans p JOIN services s ON s.id = p.service_id "
            "WHERE p.service_id = ? AND p.month = ?",
            (service_id, month),
        ).fetchone()
        plan = self._schedule_plan(row)
        if plan and self._has_identity_projection(connection):
            from .identity_sync import read_plan
            return read_plan(connection, plan)
        return plan

    def list_approved_schedule_plans(self, service_id: str, through_month: str) -> list[dict]:
        """Saved history through a month, excluding unpublished drafts."""
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT p.*, s.group_chat_id AS service_chat, "
                "s.group_thread_id AS service_thread "
                "FROM schedule_plans p JOIN services s ON s.id = p.service_id "
                "WHERE p.service_id = ? AND p.month <= ? AND p.approved_json IS NOT NULL "
                "ORDER BY p.month",
                (service_id, through_month),
            ).fetchall()
        return [self._schedule_plan(row) for row in rows]

    @staticmethod
    def editor_service(connection, service_id):
        return dict(connection.execute(
            "SELECT id, name, enabled, group_chat_id, group_thread_id, "
            "schedule_publication_format, schedule_publication_show_changes, "
            "schedule_publication_update, schedule_publication_switch, "
            "(SELECT chat_id FROM max_group_chats WHERE service_id=services.id) AS max_chat_id "
            "FROM services WHERE id=?", (service_id,),
        ).fetchone())

    @staticmethod
    def editor_max_delivery(connection, service_id, month, chat_id):
        row = connection.execute(
            "SELECT next_part, parts_json, replacement_json, rejected, schedule_approved_at, schedule_notes_stale "
            "FROM max_messages "
            "WHERE service_id=? AND chat_id=? AND event_key LIKE ? ORDER BY id DESC LIMIT 1",
            (service_id, chat_id, f"schedule:{month}:%"),
        ).fetchone()
        failed = connection.execute(
            "SELECT 1 FROM max_schedule_failures WHERE service_id=? AND month=? AND chat_id=?",
            (service_id, month, chat_id),
        ).fetchone()
        return row, failed is not None

    @staticmethod
    def _editor_owners_json(slots, people, previous=(), *, unlinked=()):
        """Only newly assigned slots can take the current owner of a roster key."""
        from .schedule_plan import _unlinked_one_off

        roster = {p["key"]: p for p in people if p["in_roster"] and p["telegram_id"]}
        saved = {(item["sunday"], item["task"], item["key"]): item for item in previous}
        # A missing person's temporary key encodes their original identity.
        # Never match by the plain name, which may now belong to someone else.
        former = {_unlinked_one_off(item): item for item in unlinked if item["telegram_id"]}
        owners = []
        for day, tasks in slots.items():
            for task, keys in tasks.items():
                for key in keys:
                    owner = saved.get((day, task, key)) or roster.get(key) or former.get(key)
                    if owner:
                        owners.append({"sunday": day, "task": task, "key": key, "name": owner["name"],
                                       "telegram_id": owner["telegram_id"]})
        return json.dumps(owners, ensure_ascii=False)

    @staticmethod
    def _removed_owner_history(history, previous, owners):
        """Keep a removed owner's last date away from future users of the same key."""
        from .schedule_plan import _unlinked_one_off

        dates = json.loads(history)
        # A newly shared key is already ambiguous before the last old
        # assignment disappears. Only the previous snapshot can disambiguate it.
        old, current = {}, {}
        for snapshot, index in ((previous, old), (json.loads(owners), current)):
            for item in snapshot:
                if item["telegram_id"]:
                    index.setdefault(item["key"], {})[item["telegram_id"]] = item
        for key in old.keys() & dates.keys():
            if old[key].keys() == current.get(key, {}).keys():
                continue
            value = dates.pop(key)
            if len(old[key]) == 1:
                target = _unlinked_one_off(next(iter(old[key].values())))
                dates[target] = max(dates.get(target, ""), value)
        return json.dumps(dates, ensure_ascii=False)

    @staticmethod
    def save_editor_draft(connection, plan, people, *, edited):
        """Pin the selected accounts with the same transaction as the editor's slot changes."""
        from .schedule_plan import _approved_identities

        unlinked = plan.get("editor_owners")
        if unlinked is None:
            # A copied approval or a legacy draft may already contain missing people.
            unlinked = _approved_identities(plan, people)
        owners = ServiceRegistry._editor_owners_json(plan["slots"], people, unlinked=unlinked)
        connection.execute(
            "UPDATE schedule_plans SET slots_json=?, days_json=?, editor_draft=1, editor_owners_json=?, "
            "last_served_json=?, "
            "edited=CASE WHEN ? THEN 1 ELSE edited END, updated_at=CASE WHEN ? THEN ? ELSE updated_at END "
            "WHERE service_id=? AND month=?",
            (json.dumps(plan["slots"], ensure_ascii=False), json.dumps(plan["days"], ensure_ascii=False),
             owners, ServiceRegistry._removed_owner_history(
                 json.dumps(plan["last_served"], ensure_ascii=False), unlinked, owners),
             edited, edited, _utc_now(), plan["service_id"], plan["month"]),
        )

    def save_schedule_draft(
        self,
        service_id: str,
        month: str,
        *,
        run_id: int | None,
        dates: list[str],
        tasks: list[dict],
        slots: dict,
        last_served: dict,
        note: str | None = None,
        expected_updated_at=_UNSET,
        expected_people: list[dict] | None = None,
        expected_together=_UNSET,
        days: dict | None = None,
        actor_id: int | None = None,
        archive_previous: bool = True,
        expected_editor_version: str | None = None,
    ) -> dict:
        """Предложенный (пересчитанный) график: рабочая копия заменяется,
        ручные правки сбрасываются; утверждённая копия остаётся."""
        with self._connection(actor=actor_id, origin="poll" if run_id is not None else "auto") as connection:
            # History distinguishes an explicit manual recalculation from a replay.
            if actor_id is not None:
                connection.recalculated_draft = (service_id, month, "draft")
            connection.execute("BEGIN IMMEDIATE")
            if expected_editor_version is not None:
                from .schedule_editor import require_editor_version
                require_editor_version(self, actor_id, service_id, month, expected_editor_version, connection=connection)
            if actor_id is not None:
                self._require_service_editor(connection, actor_id, service_id)
            if expected_together is not _UNSET and expected_together != self.together_revision(
                service_id, month, connection=connection,
            ):
                raise StaleDraftRefresh("Настройка пары, ответы или связанный график изменились во время расчёта.")
            if expected_updated_at is not _UNSET:
                current = connection.execute(
                    "SELECT updated_at FROM schedule_plans WHERE service_id = ? AND month = ?",
                    (service_id, month),
                ).fetchone()
                if (current["updated_at"] if current else None) != expected_updated_at:
                    raise StaleDraftRefresh("График изменился во время расчёта.")
                if expected_people is not None and self.readiness_people(
                    service_id, connection=connection,
                ) != expected_people:
                    raise StaleDraftRefresh("Состав изменился во время расчёта.")
            self._require_service(connection, service_id)
            # A service without «Вместе» pairs has no together revision.
            # Compare the calculated links and their modes in the write transaction.
            def dependencies(catalog):
                return {item["name"]: dependency_fields(item) for item in catalog
                        if item.get("requires_any")}

            if dependencies(tasks) != dependencies(self.list_service_tasks(service_id, connection=connection)):
                raise StaleDraftRefresh("Связь задач изменилась во время расчёта. Пересчитайте график.")
            if archive_previous and (actor_id is not None or run_id is not None):
                from .draft_archive import capture
                active = self.get_schedule_plan(service_id, month, connection=connection)
                # A lost Telegram response can leave the poll closed without
                # archiving the old draft. Protect it on the first calculation
                # for that run, but keep automatic refreshes of the same run quiet.
                if active and (
                    active["run_id"] != run_id
                    or (actor_id is not None and (
                        active["slots"], active["tasks"], active["days"], active["dates"],
                    ) != (slots, tasks, days or {}, dates))
                ):
                    capture(connection, active, actor_id, "calculate")
            if connection.projected and last_served:
                from .draft_archive import pin_unassigned_history
                people = self.readiness_people(service_id, connection=connection)
                last_served = pin_unassigned_history(connection, service_id, month, people, slots, last_served)
            connection.execute(
                "INSERT INTO schedule_plans (service_id, month, run_id, "
                "dates_json, tasks_json, slots_json, last_served_json, note, "
                "edited, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?) "
                "ON CONFLICT(service_id, month) DO UPDATE SET "
                "run_id = excluded.run_id, source = 'poll', "
                "dates_json = excluded.dates_json, "
                "tasks_json = excluded.tasks_json, "
                "slots_json = excluded.slots_json, "
                "last_served_json = excluded.last_served_json, "
                "note = excluded.note, edited = 0, editor_draft = 0, editor_owners_json = NULL, days_json = '{}', "
                "updated_at = excluded.updated_at",
                (
                    service_id, month, run_id, json.dumps(dates),
                    json.dumps(tasks, ensure_ascii=False),
                    json.dumps(slots, ensure_ascii=False),
                    json.dumps(last_served, ensure_ascii=False),
                    note, _utc_now(),
                ),
            )
            if days:
                connection.execute(
                    "UPDATE schedule_plans SET days_json=? WHERE service_id=? AND month=?",
                    (json.dumps(days, ensure_ascii=False), service_id, month),
                )
        return self.get_schedule_plan(service_id, month)

    def rename_plan_task(
        self, service_id: str, month: str, old: str, new: str,
    ) -> dict:
        """Переименовать задачу в рабочей копии графика (служение без задач
        переименовано в каталоге). Утверждённая копия — как опубликовано:
        график становится «с правками», и «✅ Утвердить изменения»
        опубликует новое название (одной строкой в списке изменений)."""
        def renamed(slots: dict) -> str:
            return json.dumps({
                day: {(new if task == old else task): people
                      for task, people in day_tasks.items()}
                for day, day_tasks in slots.items()
            }, ensure_ascii=False)

        # Чтение и запись — в одной транзакции: параллельная правка графика
        # не затрётся старой копией.
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT tasks_json, slots_json, days_json, editor_owners_json FROM schedule_plans "
                "WHERE service_id = ? AND month = ?",
                (service_id, month),
            ).fetchone()
            if row is None:
                raise ValueError("График не найден.")
            tasks = [
                {**task, "name": new, "implicit": True}
                if task["name"] == old else task
                for task in json.loads(row["tasks_json"])
            ]
            days = {}
            for day, entries in json.loads(row["days_json"] or "{}").items():
                days[day] = {}
                for key, offset in entries.items():
                    person, task = split_day_key(key)
                    days[day][task_day_key(person, new) if task == old else key] = offset
            owners = row["editor_owners_json"]
            if owners is not None:
                owners = json.dumps([
                    {**item, "task": new} if item["task"] == old else item for item in json.loads(owners)
                ], ensure_ascii=False)
            connection.execute(
                "UPDATE schedule_plans SET tasks_json = ?, slots_json = ?, days_json = ?, "
                "editor_owners_json = ?, updated_at = ? WHERE service_id = ? AND month = ?",
                (
                    json.dumps(tasks, ensure_ascii=False),
                    renamed(json.loads(row["slots_json"])),
                    json.dumps(days, ensure_ascii=False), owners, _utc_now(),
                    service_id, month,
                ),
            )
        return self.get_schedule_plan(service_id, month)

    def _require_enabled_editor_tasks(self, connection, service_id, names):
        """A task may have been disabled since the Telegram editor was opened."""
        from .schedule_plan import disabled_schedule_tasks

        hidden = disabled_schedule_tasks(self.list_service_tasks(service_id, connection=connection))
        if any(normalized_name(name) in hidden for name in names):
            raise ValueError("Задача выключена. Откройте редактирование графика заново.")

    def set_schedule_day(
        self, actor_id: int, service_id: str, month: str, day: str, key: str,
        offset: int | None, *, task: str | None = None, only_enabled_tasks: bool = False,
    ) -> dict:
        """Разовый день человека или одного назначения; None — как обычно."""
        _validate_positive_id(actor_id, "actor_id")
        if offset is not None and (
            isinstance(offset, bool) or not isinstance(offset, int)
            or not -6 <= offset <= 6
        ):
            raise ValueError("День: от вс −6 до вс +6.")
        with self._connection(actor=actor_id, origin="manual") as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service_editor(connection, actor_id, service_id)
            row = connection.execute(
                "SELECT days_json, slots_json FROM schedule_plans "
                "WHERE service_id = ? AND month = ?",
                (service_id, month),
            ).fetchone()
            if row is None:
                raise ValueError("График не найден — откройте его заново.")
            days = json.loads(row["days_json"] or "{}")
            if task is not None:
                if only_enabled_tasks:
                    self._require_enabled_editor_tasks(connection, service_id, [task])
                slots = json.loads(row["slots_json"])
                if key not in slots.get(day, {}).get(task, []):
                    raise ValueError("Участник больше не назначен на эту задачу.")
                task_key = task_day_key(key, task)
                if offset is None and key not in days.get(day, {}):
                    days.get(day, {}).pop(task_key, None)
                else:
                    days.setdefault(day, {})[task_key] = offset
            else:
                # Прежний общий перенос заменяет отдельные дни задач.
                for other in list(days.get(day, {})):
                    if split_day_key(other)[0] == key and other != key:
                        days[day].pop(other)
                if offset is None:
                    days.get(day, {}).pop(key, None)
                else:
                    days.setdefault(day, {})[key] = offset
            if not days.get(day):
                days.pop(day, None)
            self.task_assignment_warnings(
                service_id, json.loads(row["slots_json"]), days=days, month=month,
                connection=connection,
            )
            connection.execute(
                "UPDATE schedule_plans SET days_json = ?, edited = 1, "
                "updated_at = ? WHERE service_id = ? AND month = ?",
                (
                    json.dumps(days, ensure_ascii=False), _utc_now(),
                    service_id, month,
                ),
            )
        return self.get_schedule_plan(service_id, month)

    @staticmethod
    def _draft_edit_issues(tasks, previous, slots, skills, approved):
        """Only defer existing duty errors on untouched Sundays while fixing another one."""
        if previous.keys() != slots.keys():
            return []
        existing = []

        def remember(issue):
            if issue["kind"] in ("required", "qualification") and issue not in approved:
                existing.append(issue)
            return False

        assignment_issues(tasks, previous, skills, complete=False, accept_exception=remember)
        unchanged = [i for i in existing if previous[i["day"]] == slots[i["day"]]]
        # Changed dates still undergo full validation, so at least one error
        # must be fixed for this edit to succeed.
        return unchanged if len(unchanged) < len(existing) else []

    def transfer_draft_replacements(
        self, actor_id: int, service_id: str, month: str, expected_revision: str,
        expected_options: list[dict], choices: dict[int, bool],
        *, source_day: str | None = None,
    ) -> dict:
        """Перенести подтверждённые замены только в рабочую копию графика."""
        from . import schedule_plan
        from .readiness import week_bundles

        _validate_positive_id(actor_id, "actor_id")
        with self._connection(actor=actor_id, origin="transfer") as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            plan = self.get_schedule_plan(service_id, month, connection=connection)
            if (plan is None or plan["approved"] is None
                    or schedule_plan.revision(plan) != expected_revision):
                raise StaleDraftRefresh("График изменился. Откройте перенос замен заново.")
            if source_day is not None and source_day not in plan["dates"]:
                raise StaleDraftRefresh("Дата изменилась. Откройте черновик заново.")
            options = schedule_plan.draft_replacement_options(
                self, plan, connection=connection, source_day=source_day,
            )
            if options != expected_options:
                raise StaleDraftRefresh("Замены изменились. Откройте перенос замен заново.")
            for option in options:
                if option["error"]:
                    raise ValueError(option["error"])
            conflicts = {index for index, option in enumerate(options) if option["conflict"]}
            if (not isinstance(choices, dict) or set(choices) != conflicts
                    or any(type(index) is not int or type(value) is not bool
                           for index, value in choices.items())):
                raise ValueError("Выберите вариант для каждого расхождения.")

            slots = {day: tasks.copy() for day, tasks in plan["slots"].items()}
            task_names = {task["name"] for task in plan["tasks"]}
            assignment_days = {}
            incoming = {}
            for index, option in enumerate(options):
                if not choices.get(index, True):
                    continue
                day, task = option["day"], option["task"]
                proposed = option["proposed"]
                if (day not in plan["dates"] or task not in task_names or (day, task) in incoming
                        or slots.get(day, {}).get(task, []) != option["current"]
                        or len(proposed) != len(set(proposed))):
                    raise ValueError("Проверьте даты и назначения в черновике перед переносом.")
                slots.setdefault(day, {})[task] = proposed
                incoming[day, task] = set(proposed) - set(option["current"])
                for key, offset in option.get("offsets", {}).items():
                    assignment_days[day, task, key] = offset
            if slots == plan["slots"] and not assignment_days:
                return plan

            # Check only the final arrangement: one transfer can free the
            # substitute for another task in the same week.
            bundles = week_bundles(self, service_id, connection=connection)
            result = {**plan, "slots": slots}
            for (day, task), keys in incoming.items():
                busy = schedule_plan.busy_on(result, day, task, bundles)
                for key in keys:
                    if key in busy:
                        raise ValueError(f"{day} · {task}: участник занят на задаче «{busy[key]}».")
            return self.set_schedule_slots(
                actor_id, service_id, month, slots, validate_new_people=True,
                assignment_days=assignment_days, connection=connection,
            )

    def set_schedule_slots(
        self, actor_id: int, service_id: str, month: str, slots: dict,
        *, validate_new_people: bool = False, new_members: Sequence[dict] = (),
        assignment_days: dict[tuple[str, str, str], int] | None = None, connection=None,
        expected_accounts: dict[str, int | None] | None = None,
        only_enabled_tasks: bool = False,
    ) -> dict:
        """Ручная правка графика админом служения («✏️ Изменить»). Разовые
        дни убранных из даты людей отбрасываются. Привязки новых участников
        из Telegram сохраняются только вместе с их назначениями."""
        _validate_positive_id(actor_id, "actor_id")
        with nullcontext(connection) if connection is not None else self._connection(actor=actor_id, origin="manual") as connection:
            if not connection.in_transaction:
                connection.execute("BEGIN IMMEDIATE")
            self._require_service_editor(connection, actor_id, service_id)
            row = connection.execute(
                "SELECT tasks_json, days_json, slots_json, editor_draft, editor_owners_json, last_served_json FROM schedule_plans "
                "WHERE service_id = ? AND month = ?",
                (service_id, month),
            ).fetchone()
            if row is None:
                raise ValueError("График не найден — откройте его заново.")
            from .task_calendar import check_slots
            check_slots(json.loads(row["tasks_json"]), slots)
            old_slots = json.loads(row["slots_json"])
            if only_enabled_tasks:
                changed_tasks = set()
                for day in old_slots.keys() | slots.keys():
                    old, new = old_slots.get(day, {}), slots.get(day, {})
                    changed_tasks.update(
                        task for task in old.keys() | new.keys() if old.get(task, []) != new.get(task, [])
                    )
                self._require_enabled_editor_tasks(connection, service_id, changed_tasks)
            plan_tasks = self.plan_tasks(service_id, connection=connection)
            for member in new_members:
                day, name = member["day"], member["name"]
                member_tasks = member["tasks"] if "tasks" in member else [member["task"]]
                telegram_id = member["telegram_id"]
                if (not member_tasks or any(
                        name not in slots.get(day, {}).get(task, ())
                        or name in old_slots.get(day, {}).get(task, ())
                        for task in member_tasks)
                        or any(not compatible(plan_tasks, task, other)
                               for task, other in combinations(member_tasks, 2))
                        or connection.execute(
                            "SELECT 1 FROM service_members WHERE service_id=? "
                            "AND (name=? OR telegram_id=?) UNION ALL "
                            "SELECT 1 FROM responsible_contacts WHERE service_id=? "
                            "AND (name=? OR telegram_id=?) LIMIT 1",
                            (service_id, name, telegram_id, service_id, name, telegram_id),
                        ).fetchone()):
                    raise ValueError("Состав изменился — выберите участника заново.")
                self.bind_service_member(
                    actor_id, service_id, name, telegram_id, member["username"],
                    tasks=member_tasks, from_readiness=True, connection=connection,
                )
            if expected_accounts is not None or validate_new_people or new_members or row["editor_draft"]:
                roster = self.readiness_people(service_id, connection=connection)
            if expected_accounts is not None:
                # The roster key may survive a rebind between rendering and confirmation.
                expected = {**expected_accounts, **{m["name"]: m["telegram_id"] for m in new_members}}
                current = {p["key"]: p.get("telegram_id") for p in roster}
                for day, tasks in slots.items():
                    for task, people in tasks.items():
                        added = set(people).difference(old_slots.get(day, {}).get(task, ()))
                        if any(k not in expected or k not in current or current[k] != expected[k] for k in added):
                            raise ValueError("Состав изменился — выберите участника заново.")
            if validate_new_people or new_members:
                eligible = {
                    person["key"]: set(person["tasks"]) for person in roster
                }
                for day, tasks in slots.items():
                    for task, people in tasks.items():
                        existing = set(old_slots.get(day, {}).get(task, ()))
                        if any(
                            task not in eligible.get(person, set())
                            for person in people if person not in existing
                        ):
                            raise ValueError(
                                "Состав или задачи участников изменились — "
                                "откройте график и выберите участников заново."
                            )
            days = {}
            for day, people_days in json.loads(row["days_json"] or "{}").items():
                serving = {
                    key for people in slots.get(day, {}).values()
                    for key in people
                }

                def stays(key: str) -> bool:
                    person, task = split_day_key(key)
                    if task is None:
                        return person in serving
                    return person in slots.get(day, {}).get(task, [])

                kept = {
                    key: offset for key, offset in people_days.items()
                    if stays(key)
                }
                if kept:
                    days[day] = kept
            for (day, task, key), offset in (assignment_days or {}).items():
                if (key not in slots.get(day, {}).get(task, ())
                        or type(offset) is not int or not -6 <= offset <= 6):
                    raise ValueError("Проверьте день назначения перед переносом замены.")
                days.setdefault(day, {})[task_day_key(key, task)] = offset
            owners = row["editor_owners_json"]
            history = row["last_served_json"]
            previous, checked, checked_days = old_slots, slots, days
            if row["editor_draft"]:
                if owners is None:
                    from .schedule_plan import _approved_identities

                    plan = self.get_schedule_plan(service_id, month, connection=connection)
                    # The legacy draft view applied each known approved
                    # account to every retained occurrence of its key.
                    by_key = {item["key"]: item for item in _approved_identities(plan, roster)}
                    retained = [
                        {**by_key[key], "sunday": day, "task": task}
                        for day, tasks in old_slots.items() for task, keys in tasks.items()
                        for key in keys if key in by_key
                    ]
                else:
                    retained = [
                        item for item in json.loads(owners)
                        if item["key"] in old_slots.get(item["sunday"], {}).get(item["task"], ())
                    ]
                # If a reused key gains another duty, keep a personal date
                # override only on the original account's retained duties.
                current = {p["key"]: p["telegram_id"] for p in roster if p["in_roster"]}
                for item in retained:
                    day, key = item["sunday"], item["key"]
                    if key not in days.get(day, {}) or item["telegram_id"] == current.get(key):
                        continue
                    assigned = {task for task, keys in slots[day].items() if key in keys}
                    original = {task for task, keys in old_slots[day].items() if key in keys}
                    if assigned - original:
                        offset = days[day].pop(key)
                        for task in assigned & original:
                            days[day].setdefault(task_day_key(key, task), offset)
                        if not days[day]:
                            del days[day]
                owners = self._editor_owners_json(slots, roster, retained)
                history = self._removed_owner_history(history, retained, owners)
                if dependent_tasks(plan_tasks):
                    from .schedule_editor import _draft_view

                    # The same raw key can identify a retained team member and
                    # a newly assigned, different account on the extra duty.
                    source = {"editor_draft": True, "editor_owners": retained}
                    previous = _draft_view({**source, "slots": old_slots, "days": {}}, roster)["slots"]
                    view = _draft_view({**source, "slots": slots, "days": days}, roster)
                    checked, checked_days = view["slots"], view["days"]
            self.task_assignment_warnings(
                service_id, checked, days=checked_days, month=month, connection=connection,
                tasks=plan_tasks, previous_draft=previous,
            )
            connection.execute(
                "UPDATE schedule_plans SET slots_json = ?, days_json = ?, "
                "editor_owners_json = ?, last_served_json = ?, edited = 1, updated_at = ? WHERE service_id = ? AND month = ?",
                (
                    json.dumps(slots, ensure_ascii=False),
                    json.dumps(days, ensure_ascii=False), owners, history, _utc_now(),
                    service_id, month,
                ),
            )
            # Read back before commit so a failed read rolls back both writes.
            return self.get_schedule_plan(service_id, month, connection=connection)

    @staticmethod
    def schedule_plan_version(plan: dict | None) -> str:
        if plan is None:
            return hashlib.sha256(b"null").hexdigest()
        return hashlib.sha256(json.dumps(
            plan, sort_keys=True, ensure_ascii=False,
        ).encode("utf-8")).hexdigest()

    def _invalidate_assembly_notes(self, connection, before, after):
        from .schedule_plan import _assembly_notes

        self._mark_changed_note_publications(connection, _assembly_notes(before), _assembly_notes(after))

    def _check_published_notes(self, connection, service_id, month, published_notes):
        """A first send may have been in flight when the notes cache changed."""
        if service_id == "assembly" and published_notes is not None:
            from .schedule_plan import _saved_schedule_notes

            current = _saved_schedule_notes(self, service_id, connection=connection)
            if current != published_notes:
                self._mark_changed_note_publications(connection, published_notes, current, only_month=month)

    def _mark_changed_note_publications(self, connection, old, new, *, only_month=None):
        """A shifted assignment may display a note from a neighboring sheet."""
        from .schedule_plan import plan_events, schedule_note_days

        changed = {day for day in old.keys() | new.keys() if old.get(day) != new.get(day)}
        # A task may move up to six days either side of its approved Sunday.
        months = {only_month} if only_month else {
            (date.fromisoformat(day) + timedelta(days=offset)).strftime("%Y-%m")
            for day in changed for offset in (-6, 6)
        }
        people = None
        for month in months:
            plan = self.get_schedule_plan("assembly", month, connection=connection)
            if not plan or not plan["approved"]:
                continue
            # Each MAX chat retains its latest publication across rebindings.
            max_posts = connection.execute(
                "SELECT id, schedule_note_days_json FROM max_messages WHERE id IN ("
                "SELECT MAX(id) FROM max_messages WHERE service_id='assembly' "
                "AND event_key LIKE ? GROUP BY chat_id)",
                (f"schedule:{month}:%",),
            ).fetchall()
            telegram = schedule_publications(plan)
            telegram_days = dict((plan.get("baseline") or {}).get("telegram_note_days", {}))
            missing = telegram.keys() - telegram_days.keys()
            legacy_max_days = None
            if missing or any(row["schedule_note_days_json"] is None for row in max_posts):
                # Legacy posts may still show tasks disabled after publication.
                if people is None:
                    people = self.readiness_people("assembly", connection=connection)
                actual = {event.event_date.isoformat() for event in plan_events(plan, people)}
                for fmt in missing:
                    telegram_days[fmt] = schedule_note_days(plan, actual, task_headings=fmt == "text")
                legacy_max_days = schedule_note_days(plan, actual, task_headings=True)
            if any(not changed.isdisjoint(telegram_days[fmt]) for fmt in telegram):
                connection.execute(
                    "UPDATE schedule_plans SET publication_stale=1, updated_at=? "
                    "WHERE service_id='assembly' AND month=?",
                    (_utc_now(), month),
                )
            for row in max_posts:
                days = (json.loads(row["schedule_note_days_json"]) if row["schedule_note_days_json"] is not None
                        else legacy_max_days)
                if not changed.isdisjoint(days):
                    connection.execute("UPDATE max_messages SET schedule_notes_stale=1 WHERE id=?", (row["id"],))

    @staticmethod
    def _write_schedule_notes(connection, source_key: str, digest: str, payload: str) -> None:
        connection.execute(
            "INSERT INTO schedule_notes VALUES (?, ?, ?, ?) "
            "ON CONFLICT(source_key) DO UPDATE SET digest=excluded.digest, "
            "checked_at=excluded.checked_at, notes_json=excluded.notes_json",
            (source_key, digest, _utc_now(), payload),
        )

    def save_schedule_notes(self, source_key: str, digest: str, notes: list) -> None:
        payload = json.dumps(notes, ensure_ascii=False)
        with self._connection(notify=False) as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT digest, notes_json FROM schedule_notes WHERE source_key=?",
                (source_key,),
            ).fetchone()
            if previous:
                from .assembly import protect
                notes = protect(connection, source_key, json.loads(previous["notes_json"]), notes)
                payload = json.dumps(notes, ensure_ascii=False)
            changed = previous is None or (
                previous["digest"] != digest or previous["notes_json"] != payload
            )
            if changed and source_key == getattr(self, "schedule_source_key", None):
                self._invalidate_assembly_notes(
                    connection, json.loads(previous["notes_json"]) if previous else [], notes,
                )
            self._write_schedule_notes(connection, source_key, digest, payload)
        if changed and self.on_change is not None:
            self.on_change()

    def get_schedule_notes(self, source_key: str, *, connection=None) -> list:
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            row = connection.execute(
                "SELECT notes_json FROM schedule_notes WHERE source_key=?",
                (source_key,),
            ).fetchone()
        return json.loads(row["notes_json"]) if row else []

    def _import_assembly_notes(self, connection, month: str, notes_by_day: dict) -> bool:
        """Replace only the confirmed month. A candidate may span adjacent sheets."""
        source_key = getattr(self, "schedule_source_key", None)
        if not source_key:
            return False
        previous = self.get_schedule_notes(source_key, connection=connection)
        current, retained = [], []
        for row in previous:
            if row[0] == "assembly" and row[1].startswith(month + "-"):
                current.append(row)
            else:
                retained.append(row)
        imported = [
            ["assembly", day, label, value]
            for day, notes in sorted(notes_by_day.items()) if day.startswith(month + "-")
            for label, value in notes
        ]
        if sorted(current, key=lambda row: row[1]) == imported:
            return False
        self._invalidate_assembly_notes(connection, current, imported)
        payload = json.dumps(retained + imported, ensure_ascii=False)
        # A partial refresh cannot attest to the digest of the complete workbook.
        digest = "partial:" + hashlib.sha256(payload.encode()).hexdigest()
        self._write_schedule_notes(connection, source_key, digest, payload)
        return True

    def excel_roster_changes(
        self, service_id: str, new_tasks: Sequence[str],
        assignments: Sequence[tuple[str, str]], *, connection=None,
    ) -> list[dict]:
        """Новые задачи и изменения состава только по назначениям выбранного листа."""
        with nullcontext(connection) if connection is not None else self._connection() as connection:
            catalog = self.list_service_tasks(service_id, connection=connection)
            reserved = {
                normalized_name(name) for task in catalog
                for name in (task["name"], *task["aliases"])
            }
            if any(
                not task or len(task) > 60 or "\x00" in task
                or normalized_name(task) in reserved
                for task in new_tasks
            ):
                raise ValueError("Новая задача недоступна. Загрузите Excel заново.")
            enabled = {task["name"] for task in self.plan_tasks(service_id, connection=connection)}
            people = self.readiness_people(service_id, connection=connection)
            by_key = {person["key"]: person for person in people}
            names = {normalized_name(person["name"]) for person in people}
            excluded = {
                row["name"] for row in connection.execute(
                    "SELECT name FROM service_member_exclusions WHERE service_id = ?",
                    (service_id,),
                )
            }
            changes = [
                {"kind": "task", "task": task} for task in new_tasks
            ]
            for task, key in assignments:
                person = by_key.get(key)
                if task not in enabled and task not in new_tasks:
                    continue
                if person is None:
                    # Одноимённые аккаунты требуют ручного выбора в «Ответственных».
                    if normalized_name(key) in names:
                        continue
                    if task not in new_tasks and key not in excluded:
                        continue
                elif person["in_roster"] and task in person["tasks"]:
                    continue
                changes.append({
                    "kind": "assignment", "task": task, "key": key,
                    "name": person["name"] if person else key,
                    "telegram_id": person["telegram_id"] if person else None,
                    "username": person["username"] if person else "",
                })
            return changes

    def _apply_excel_roster_changes(self, connection, actor_id, service_id, changes) -> None:
        now = _utc_now()
        for change in changes:
            task = change["task"]
            if change["kind"] == "task":
                connection.execute(
                    "INSERT INTO service_tasks (service_id, name, position, source) "
                    "SELECT ?, ?, COALESCE(MAX(position), -1) + 1, 'admin' "
                    "FROM service_tasks WHERE service_id = ?",
                    (service_id, task, service_id),
                )
                continue
            name = change["name"]
            owner = self._require_unambiguous_contact(connection, service_id, name)
            if owner is not None and owner != change["telegram_id"]:
                raise ValueError("Уточните участника перед загрузкой графика.")
            member = connection.execute(
                "SELECT tasks_json, tasks_manual FROM service_members "
                "WHERE service_id = ? AND name = ?", (service_id, name),
            ).fetchone()
            tasks = json.loads(member["tasks_json"]) if member else []
            if change["telegram_id"] and (member is None or not member["tasks_manual"]):
                tasks.extend(
                    row["task"] for row in connection.execute(
                        "SELECT task FROM responsible_contacts WHERE service_id = ? "
                        "AND name = ? AND telegram_id = ? ORDER BY task",
                        (service_id, name, change["telegram_id"]),
                    )
                )
            connection.execute(
                "INSERT INTO service_members (rowid, service_id, name, telegram_id, username, "
                "tasks_json, source, tasks_manual, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'manual', 1, ?) "
                "ON CONFLICT(rowid) DO UPDATE SET tasks_json = excluded.tasks_json, "
                "source = CASE WHEN in_list = 0 THEN 'manual' ELSE service_members.source END, "
                "tasks_manual = 1, updated_at = excluded.updated_at",
                (member_key_migration.roster_row(connection, service_id, name),
                 service_id, name, change["telegram_id"], change["username"],
                 json.dumps(list(dict.fromkeys([*tasks, task])), ensure_ascii=False), now),
            )
            self._clear_member_exclusion(connection, service_id, name)
            if change["telegram_id"]:
                connection.execute(
                    "INSERT OR IGNORE INTO responsible_contacts (rowid, service_id, task, name, "
                    "telegram_id, username, updated_by, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        delivery_key_migration.contact_row(connection, service_id, task, name, change["telegram_id"]),
                        service_id, task, name, change["telegram_id"], change["username"], actor_id, now),
                )

    @staticmethod
    def _refresh_replaced_reminders(connection, service_id, month):
        # Reapproval retires earlier replacements. Never change their replay
        # order. For legacy rows the Sunday may be up to six days away.
        connection.execute(
            "INSERT INTO runtime_counters(name,next_value) VALUES ('replacement_revision',1) "
            "ON CONFLICT(name) DO UPDATE SET next_value=next_value+1"
        )
        connection.execute(
            "UPDATE schedule_plans SET reminder_revision="
            "(SELECT next_value FROM runtime_counters WHERE name='replacement_revision') "
            "WHERE service_id=? AND month=?",
            (service_id, month),
        )
        connection.execute(
            "UPDATE service_replacements SET approval_revision="
            "(SELECT next_value FROM runtime_counters WHERE name='replacement_revision') "
            "WHERE service_id=? AND (substr(source_sunday,1,7)=? OR "
            "(source_sunday IS NULL AND event_date BETWEEN date(?,'-6 days') "
            "AND date(?,'+1 month','+5 days')))",
            (service_id, month, month + "-01", month + "-01"),
        )

    def schedule_replacement_version(self, service_id: str, *, connection=None) -> str:
        with nullcontext(connection) if connection is not None else self._connection() as db:
            rows = db.execute(
                "SELECT * FROM service_replacements WHERE service_id=? ORDER BY rowid", (service_id,),
            )
            return self.schedule_plan_version({"rows": [dict(row) for row in rows]})

    def _check_schedule_replacements(self, db, service_id, expected):
        if expected is not None and self.schedule_replacement_version(service_id, connection=db) != expected:
            raise StaleDraftRefresh("Замены изменились. Проверьте график заново.")

    def _remember_telegram_schedule(self, db, plan, *, people=None):
        if not plan or not plan["message_ids"] or plan["approved"] is None:
            return
        from .schedule_plan import telegram_schedule_snapshot

        baseline = plan["baseline"] or {"slots": plan["approved"], "days": plan["approved_days"]}
        previous = baseline.get("last_telegram")
        # Backfill an older snapshot only while that same approval is still in the chat.
        if previous is None or (
            "window" not in previous and plan["telegram_approved_at"] == plan["approved_at"]
            and previous["slots"] == plan["approved"] and previous["days"] == plan["approved_days"]
        ):
            # Excel import may change the roster later in this same transaction.
            if people is None and not plan.get("approved_slot_days"):
                people = self.readiness_people(plan["service_id"], connection=db)
            last = telegram_schedule_snapshot(plan, people)
            if previous and "slot_days" in previous:
                last["slot_days"] = previous["slot_days"]
            db.execute(
                "UPDATE schedule_plans SET baseline_json=? WHERE service_id=? AND month=?",
                (json.dumps({**baseline, "last_telegram": last}, ensure_ascii=False),
                 plan["service_id"], plan["month"]),
            )

    def import_excel_plan(
        self, actor_id: int, service_id: str, month: str, *,
        dates: list[str], tasks: list[dict], slots: dict, days: dict,
        served_offsets: dict | None = None,
        approved_slot_days: dict | None = None,
        expected_version: str | None = None,
        acknowledged_warnings: list[str] | None = None,
        excel_new_tasks: Sequence[str] = (),
        excel_roster_assignments: Sequence[tuple[str, str]] = (),
        excel_schedule_notes: dict[str, list[tuple[str, str]]] | None = None,
        expected_roster_changes: list[dict] | None = None,
        expected_catalog: list[dict] | None = None,
        expected_together: dict | None = None,
        expected_replacements: str | None = None,
        archive_previous: bool = True,
        expected_editor_version: str | None = None,
    ) -> dict:
        """«📊 График Excel» → «✅ Подтвердить» (решение 15): график месяца
        из Excel как есть — итоговый график в боте (утверждён, без
        публикации в чате). Прежний график месяца (по опросу) заменяется;
        вернуть его — снова «🔄 Пересчитать» в «📅 График»."""
        _validate_positive_id(actor_id, "actor_id")
        with self._connection(actor=actor_id, origin="excel") as connection:
            connection.execute("BEGIN IMMEDIATE")
            if expected_editor_version is not None:
                from .schedule_editor import require_editor_version
                require_editor_version(self, actor_id, service_id, month, expected_editor_version, connection=connection)
            now = _utc_now()
            self._require_service_editor(connection, actor_id, service_id)
            self._require_service(connection, service_id)
            self.check_together_revision(service_id, expected_together, connection=connection)
            self._check_schedule_replacements(connection, service_id, expected_replacements)
            if expected_catalog is not None and (
                self.list_service_tasks(service_id, connection=connection) != expected_catalog
            ):
                raise ValueError("Настройки задач изменились после предпросмотра — загрузите Excel заново.")
            catalog = self.plan_tasks(service_id, connection=connection)
            current_rules = dependent_tasks(catalog)
            names = {task["name"] for task in tasks}
            if any(
                not {duty, *anchors} <= names for duty, anchors in current_rules.items()
            ):
                raise ValueError("В импорте отсутствуют задачи обязательной смены.")
            rules = {task["name"]: dependency_fields(task) for task in catalog}
            tasks = [
                {**{key: value for key, value in task.items()
                    if key not in ("requires_any", "dependency_mode")},
                 **rules.get(task["name"], {})}
                for task in tasks
            ]
            row = connection.execute(
                "SELECT p.*, s.group_chat_id AS service_chat, "
                "s.group_thread_id AS service_thread FROM schedule_plans p "
                "JOIN services s ON s.id=p.service_id "
                "WHERE p.service_id=? AND p.month=?", (service_id, month),
            ).fetchone()
            current = self._schedule_plan(row)
            if (expected_version is not None
                    and self.schedule_plan_version(current) != expected_version):
                raise ValueError(
                    "График месяца изменился после предпросмотра — "
                    "загрузите Excel заново."
                )

            if archive_previous:
                from .draft_archive import capture
                capture(connection, current, actor_id, "excel")
            self._remember_telegram_schedule(connection, current)
            if expected_roster_changes is not None:
                changes = self.excel_roster_changes(
                    service_id, excel_new_tasks, excel_roster_assignments, connection=connection,
                )
                if changes != expected_roster_changes:
                    raise ValueError("Справочник изменился после предпросмотра — загрузите Excel заново.")
                self._apply_excel_roster_changes(connection, actor_id, service_id, changes)
                if changes:
                    self._audit(connection, actor_id, "schedule_excel_roster", service_id, {
                        "month": month,
                        "tasks": sum(change["kind"] == "task" for change in changes),
                        "assignments": sum(change["kind"] == "assignment" for change in changes),
                    })
            warnings = self.validate_task_assignments(
                service_id, slots, complete=True, month=month, days=days,
                connection=connection, tasks=tasks, approved_slot_days=approved_slot_days,
                acknowledged_warnings=acknowledged_warnings, reuse_approved=False,
            )

            def assignments_by_slot(assignments):
                return {
                    (day, task): sorted(people)
                    for day, task_slots in (assignments or {}).items()
                    for task, people in task_slots.items() if people
                }

            def rendered_tasks(snapshot):
                return [
                    (task["name"], task.get("needed", 1), task.get("day"),
                     bool(task.get("implicit")), tuple(task.get("window") or ()))
                    for task in snapshot
                ]

            if service_id == "assembly" and excel_schedule_notes is not None:
                connection.execute("UPDATE schedule_plans SET programme_json=NULL,programme_draft_json=NULL "
                                   "WHERE service_id='assembly' AND month=?", (month,))
            if (service_id == "assembly" and excel_schedule_notes is not None
                    and self._import_assembly_notes(connection, month, excel_schedule_notes)):
                # Keep the format-specific invalidation from the notes update.
                current = self.get_schedule_plan(service_id, month, connection=connection)
            publication_stale = bool(current and current["message_ids"] and (
                current["republish"] or current["publication_stale"]
                or assignments_by_slot(current["approved"]) != assignments_by_slot(slots)
                or rendered_tasks(current["approved_tasks"] or current["tasks"]) != rendered_tasks(tasks)
                or current["approval_warnings"] != warnings
                or current["approved_days"] != days
                or current["approved_slot_days"] != (approved_slot_days or {})
                or current["approved_fixed_days"]
            ))
            values = (
                json.dumps(dates), json.dumps(tasks, ensure_ascii=False),
                json.dumps(slots, ensure_ascii=False),
                json.dumps(days, ensure_ascii=False),
            )
            connection.execute(
                "INSERT INTO schedule_plans (service_id, month, run_id, "
                "source, dates_json, tasks_json, slots_json, "
                "last_served_json, note, edited, approved_json, approved_by, "
                "approved_at, chat_id, message_id, publication_stale, days_json, "
                "approved_days_json, served_offsets_json, approved_tasks_json, "
                "approved_slot_days_json, approval_warnings_json, updated_at) "
                "VALUES (?, ?, NULL, 'excel', ?, ?, ?, '{}', NULL, 0, ?, ?, ?, "
                "NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(service_id, month) DO UPDATE SET run_id = NULL, "
                "source = 'excel', dates_json = excluded.dates_json, "
                "tasks_json = excluded.tasks_json, "
                "slots_json = excluded.slots_json, last_served_json = '{}', "
                "note = NULL, edited = 0, approved_json = excluded.approved_json, "
                "approved_by = excluded.approved_by, "
                "approved_at = excluded.approved_at, republish = 0, editor_draft = 0, editor_owners_json = NULL, "
                "publication_stale = excluded.publication_stale, "
                "days_json = excluded.days_json, "
                "approved_days_json = excluded.approved_days_json, "
                "served_offsets_json = excluded.served_offsets_json, "
                "approved_tasks_json = excluded.approved_tasks_json, "
                "approved_slot_days_json = excluded.approved_slot_days_json, "
                "approved_fixed_days_json = NULL, "
                "approval_warnings_json = excluded.approval_warnings_json, approved_one_off_json = NULL, "
                "approved_exceptions_json = NULL, "
                "updated_at = excluded.updated_at",
                (
                    service_id, month, values[0], values[1], values[2],
                    values[2], actor_id, now, int(publication_stale), values[3], values[3],
                    json.dumps(served_offsets or {}, ensure_ascii=False),
                    values[1],
                    json.dumps(approved_slot_days or {}, ensure_ascii=False),
                    json.dumps(warnings, ensure_ascii=False),
                    now,
                ),
            )
            self._refresh_replaced_reminders(connection, service_id, month)
            self._audit(
                connection, actor_id, "schedule_plan_excel", service_id,
                {"month": month, "warnings": warnings},
            )
        return self.get_schedule_plan(service_id, month)

    def cancel_schedule_approval(
        self, service_id: str, month: str,
    ) -> dict | None:
        """Явная отмена утверждения. Запуск опроса сохраняет утверждение.
        Публикация (чат, id частей) остаётся — новая её заменит. → прежние
        {chat_id, message_ids}; None — утверждённого не было."""
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT chat_id, message_id, message_ids_json, publication_format, "
                "additional_publication_json "
                "FROM schedule_plans WHERE service_id = ? AND month = ? "
                "AND approved_json IS NOT NULL",
                (service_id, month),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE schedule_plans SET approved_json = NULL, "
                "approved_by = NULL, approved_at = NULL, "
                "approved_days_json = NULL, approved_tasks_json = NULL, "
                "served_offsets_json = NULL, approved_slot_days_json = NULL, "
                "approved_fixed_days_json = NULL, "
                "approval_warnings_json = NULL, approved_one_off_json = NULL, "
                "approved_exceptions_json = NULL, "
                "baseline_json = NULL, "
                # Загруженный из Excel перестаёт быть итоговым: дальше
                # график — по новому опросу.
                "source = 'poll', "
                "republish = 0, publication_stale = 0, telegram_publication_signature = NULL "
                "WHERE service_id = ? AND month = ?",
                (service_id, month),
            )
            connection.execute(
                "UPDATE max_messages SET rejected=1 WHERE service_id=? "
                "AND (parts_json IS NOT NULL OR replacement_json IS NOT NULL) AND event_key LIKE ?",
                (service_id, f"schedule:{month}:%"),
            )
        ids = (
            json.loads(row["message_ids_json"]) if row["message_ids_json"]
            else [row["message_id"]] if row["message_id"] else []
        )
        previous = {"chat_id": row["chat_id"], "message_ids": ids}
        if row["additional_publication_json"]:
            previous["publication_format"] = row["publication_format"]
            previous["additional_publication"] = json.loads(row["additional_publication_json"])
        return previous

    def check_schedule_draft(
        self, current: dict | None, expected_draft: ScheduleDraftApproval | None, *, connection=None,
    ) -> None:
        if expected_draft is None:
            return
        from .schedule_plan import approved_fixed_days, approved_slot_days

        # Compare the draft itself even on a clock tie. A failed Telegram
        # edit can independently change publication_stale during this attempt.
        if current is not None and all(
            current.get(key) == expected_draft.plan.get(key)
            for key in ("updated_at", "run_id", "dates", "tasks", "slots", "days", "approved_at", "approved")
        ):
            # A personal day can change without rewriting an unapproved draft.
            people = self.readiness_people(current["service_id"], connection=connection)
            if (approved_slot_days(current, people) == expected_draft.slot_days
                    and approved_fixed_days(current, people) == expected_draft.fixed_days):
                return
        raise StaleDraftRefresh("График изменился. Откройте предпросмотр заново.")

    def approve_schedule_without_publication(
        self, actor_id: int, service_id: str, month: str, *, expected_version: str,
        acknowledged_warnings: list[str] | None = None, expected_together: dict | None = None,
        expected_replacements: str | None = None, expected_editor_version: str | None = None,
        editor_warnings: list[str] | None = None, connection=None,
    ) -> dict:
        """Make the current draft effective without touching messages, pins or delivery queues."""
        from . import schedule_editor, schedule_plan

        _validate_positive_id(actor_id, "actor_id")
        with nullcontext(connection) if connection is not None else self._connection(actor=actor_id, origin="approve", notify=False) as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            self._require_service_editor(db, actor_id, service_id)
            self._require_service(db, service_id)
            self.check_together_revision(service_id, expected_together, connection=db)
            self._check_schedule_replacements(db, service_id, expected_replacements)
            plan = self.get_schedule_plan(service_id, month, connection=db)
            run = self.get_readiness_run(service_id, month, connection=db)
            if not schedule_editor.plan_current(run, plan) or self.schedule_plan_version(plan) != expected_version:
                raise StaleDraftRefresh("График изменился. Проверьте его заново.")
            checked = None
            if plan["editor_draft"]:
                # The Telegram approval path must enforce the same checks as the browser.
                checked = schedule_editor._execute(self, db, actor_id, service_id, month, {"action": "load"})
                if checked["errors"]:
                    raise ValueError(checked["errors"][0])
                if (checked["version"] != expected_editor_version
                        or checked["warnings"] != (editor_warnings or [])):
                    raise StaleDraftRefresh("Проверьте график и предупреждения заново.")
            people = self.readiness_people(service_id, connection=db)
            if checked is not None:
                # The roster key may already match while a returning owner's
                # history still uses the former account key.
                view = schedule_editor._draft_view(plan, people)
                if checked["slots"] != plan["slots"] or view["last_served"] != plan["last_served"]:
                    plan = view
                    self.save_editor_draft(db, plan, people, edited=True)
            offsets = schedule_plan.approved_slot_days(plan, people)
            self._remember_telegram_schedule(db, plan, people=people)
            snapshot = []
            warnings = self.validate_task_assignments(
                service_id, plan["slots"], complete=True, month=month, days=plan["days"],
                connection=db, approved_slot_days=offsets, acknowledged_warnings=acknowledged_warnings,
                editor_override=checked is not None, exception_snapshot=snapshot,
            )
            one_off = self._one_off_snapshot(plan, offsets, people, editor=checked is not None)
            if checked is not None:
                # Only pre-existing publication warnings belong in Telegram and MAX.
                warnings = [item for item in warnings if not isinstance(item, EditorAssignmentWarning)]
                exceptions = [item for item in checked["warnings"] if item not in warnings]
                if exceptions:
                    self._audit(db, actor_id, "schedule_editor_exceptions", service_id, {
                        "month": month, "version": checked["version"], "warnings": exceptions,
                    })
            db.execute(
                "UPDATE schedule_plans SET approved_json=slots_json, approved_tasks_json=tasks_json, "
                "approved_days_json=days_json, approved_by=?, approved_at=?, served_offsets_json=?, "
                "approved_slot_days_json=?, approved_fixed_days_json=?, approval_warnings_json=?, "
                "approved_one_off_json=?, approved_exceptions_json=?, editor_draft=0, editor_owners_json=NULL, republish=0, "
                "publication_stale=(message_id IS NOT NULL) "
                "WHERE service_id=? AND month=?",
                (actor_id, _utc_now(), json.dumps(schedule_plan.served_offsets(plan, people)),
                 json.dumps(offsets), json.dumps(schedule_plan.approved_fixed_days(plan, people)),
                 json.dumps(warnings, ensure_ascii=False), one_off,
                 json.dumps(snapshot, ensure_ascii=False) if snapshot else None, service_id, month),
            )
            from .assembly import publish
            publish(self, db, plan)
            self._refresh_replaced_reminders(db, service_id, month)
            self._audit(db, actor_id, "schedule_plan_approved", service_id, {
                "month": month, "warnings": warnings, "publication": False,
            })
            result = self.get_schedule_plan(service_id, month, connection=db)
        if connection is None:
            self._notify_schedule_saved()
        return result

    def approve_schedule_plan(
        self,
        actor_id: int,
        service_id: str,
        month: str,
        slots: dict,
        *,
        chat_id: int | None,
        message_id: int | None,
        updated_at: str | None = None,
        days: dict | None = None,
        served_offsets: dict | None = None,
        approved_slot_days: dict | None = None,
        approved_fixed_days: dict | None = None,
        message_ids: list[int] | None = None,
        baseline: dict | None = None,
        thread_id: int | None = None,
        target_thread_id: int | None = None,
        acknowledged_warnings: list[str] | None = None,
        publication_format: str = "text",
        additional_publication: dict | None = None,
        max_publication: MaxSchedulePublication | None = None,
        max_preparation_failed_chat: int | None = None,
        telegram_pending: bool = False,
        telegram_signature: str | None = None,
        published_notes: dict | None = None,
        expected_together: dict | None = None,
        expected_draft: ScheduleDraftApproval | None = None,
    ) -> dict:
        """«✅ Утвердить»: опубликованная копия = slots. updated_at —
        версия опубликованного графика: если дни служения сменились, пока
        шла публикация, отметка «опубликовать заново» остаётся.
        message_ids — части закреплённой публикации; baseline — график
        первой публикации (None — оставить сохранённый)."""
        _validate_positive_id(actor_id, "actor_id")
        if message_ids is None and message_id is not None:
            message_ids = [message_id]
        with self._connection(actor=actor_id, origin="approve", notify=False) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service_editor(connection, actor_id, service_id)
            self.check_together_revision(service_id, expected_together, connection=connection)
            previous = self.get_schedule_plan(service_id, month, connection=connection)
            self.check_schedule_draft(previous, expected_draft, connection=connection)
            snapshot = []
            warnings = self.validate_task_assignments(
                service_id, slots, complete=True, month=month, days=days,
                connection=connection, approved_slot_days=approved_slot_days,
                acknowledged_warnings=acknowledged_warnings, exception_snapshot=snapshot,
            )
            one_off = None
            if previous and previous["approved_one_off"]:
                from . import schedule_plan

                people = self.readiness_people(service_id, connection=connection)
                offsets = approved_slot_days or schedule_plan.approved_slot_days(
                    {**previous, "slots": slots, "days": days or {}}, people,
                )
                one_off = self._one_off_snapshot(previous, offsets, people, editor=False)
            cursor = connection.execute(
                "UPDATE schedule_plans SET approved_json = ?, approved_by = ?, "
                "approved_tasks_json = tasks_json, "
                "approved_at = ?, chat_id = ?, message_id = ?, editor_draft = 0, editor_owners_json = NULL, "
                "message_ids_json = ?, thread_id = ?, target_thread_id = ?, publication_format = ?, "
                "additional_publication_json = ?, telegram_publication_signature = ?, "
                "baseline_json = COALESCE(?, baseline_json), "
                "approved_days_json = ?, served_offsets_json = ?, "
                "approved_slot_days_json = ?, "
                "approved_fixed_days_json = ?, "
                "approval_warnings_json = ?, approved_one_off_json = ?, approved_exceptions_json = ?, "
                "republish = CASE WHEN ? IS NULL OR updated_at = ? THEN 0 "
                "ELSE republish END, publication_stale = CASE WHEN ? THEN 1 WHEN ? IS NULL OR updated_at = ? "
                "THEN 0 ELSE publication_stale END "
                "WHERE service_id = ? AND month = ?",
                (
                    json.dumps(slots, ensure_ascii=False), actor_id,
                    _utc_now(), chat_id, message_id,
                    json.dumps(message_ids) if message_ids else None,
                    thread_id, target_thread_id, publication_format,
                    json.dumps(additional_publication) if additional_publication else None,
                    telegram_signature, json.dumps(baseline, ensure_ascii=False)
                    if baseline is not None else None,
                    json.dumps(days or {}, ensure_ascii=False),
                    json.dumps(served_offsets or {}, ensure_ascii=False),
                    json.dumps(approved_slot_days or {}, ensure_ascii=False),
                    json.dumps(approved_fixed_days or {}, ensure_ascii=False),
                    json.dumps(warnings, ensure_ascii=False), one_off,
                    json.dumps(snapshot, ensure_ascii=False) if snapshot else None,
                    updated_at, updated_at, telegram_pending, updated_at, updated_at, service_id, month,
                ),
            )
            if cursor.rowcount == 0:
                raise ValueError("График не найден — откройте его заново.")
            if previous and previous.get("programme_draft_json"):
                raise ValueError("Сначала утвердите мероприятия в редакторе графика.")
            if message_id is not None and not telegram_pending:
                connection.execute(
                    "UPDATE schedule_plans SET telegram_approved_at=approved_at WHERE service_id=? AND month=?",
                    (service_id, month),
                )
            queued_max = self._try_record_max_schedule(
                connection, service_id, month, max_publication,
                preparation_failed_chat=max_preparation_failed_chat,
                telegram_signature=telegram_signature,
            )
            self._consume_schedule_cleanup(connection, service_id, month, chat_id, message_ids,
                                           additional_publication)
            self._refresh_replaced_reminders(connection, service_id, month)
            self._audit(
                connection, actor_id, "schedule_plan_approved", service_id,
                {"month": month, "warnings": warnings},
            )
            self._check_published_notes(connection, service_id, month, published_notes)
            result = self.get_schedule_plan(service_id, month, connection=connection)
            self._retain_superseded_publications(connection, service_id, month, previous, result)
        self._notify_schedule_saved()
        if not queued_max:
            result["max_queue_failed"] = True
        return result

    def _notify_schedule_saved(self):
        # A committed publication must not look rejected if a callback fails.
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:
                logging.getLogger(__name__).exception(
                    "График сохранён, но уведомление об изменении не обработано"
                )

    @staticmethod
    def _consume_schedule_cleanup(connection, service_id, month, chat_id, message_ids, additional):
        references = [(chat_id, message_ids or [])]
        if additional:
            references.append((additional.get("chat_id"), additional.get("message_ids") or []))
        for chat, ids in references:
            connection.executemany(
                "DELETE FROM pending_schedule_cleanup WHERE service_id=? AND month=? AND chat_id=? AND message_id=?",
                [(service_id, month, chat, message_id) for message_id in ids],
            )

    @staticmethod
    def _retain_superseded_publications(connection, service_id, month, previous, current):
        new = schedule_publications(current or {})
        kept = {(ref["chat_id"], message_id) for ref in new.values() for message_id in ref["message_ids"]}
        targets = {ref["chat_id"] for ref in new.values()}
        # Preserve the policy: replace posts in the target chats, leaving
        # archived messages in a formerly bound chat untouched.
        retired = {(ref["chat_id"], message_id)
                   for ref in schedule_publications(previous or {}).values()
                   if ref["chat_id"] in targets for message_id in ref["message_ids"]} - kept
        connection.executemany(
            "INSERT INTO pending_schedule_cleanup "
            "(service_id, month, chat_id, message_id, created_at, superseded) VALUES (?, ?, ?, ?, ?, 1) "
            "ON CONFLICT(service_id,chat_id,message_id) DO UPDATE SET superseded=1",
            [(service_id, month, chat, message_id, _utc_now()) for chat, message_id in retired],
        )

    def retain_schedule_cleanup(self, service_id: str, month: str, chat_id: int,
                                message_ids: Sequence[int]) -> None:
        date.fromisoformat(month + "-01")
        if isinstance(chat_id, bool) or not isinstance(chat_id, int) or chat_id == 0:
            raise ValueError("Некорректный чат")
        for message_id in message_ids:
            _validate_positive_id(message_id, "message_id")
        with self._connection(notify=False) as connection:
            self._require_service(connection, service_id)
            connection.executemany(
                "INSERT OR IGNORE INTO pending_schedule_cleanup "
                "(service_id, month, chat_id, message_id, created_at) VALUES (?, ?, ?, ?, ?)",
                [(service_id, month, chat_id, message_id, _utc_now()) for message_id in message_ids],
            )

    def list_schedule_cleanup(self, service_id: str, *, month: str | None = None, superseded=False) -> list[dict]:
        if month is not None:
            date.fromisoformat(month + "-01")
        with self._connection(notify=False) as connection:
            return [dict(row) for row in connection.execute(
                "SELECT month, chat_id, message_id FROM pending_schedule_cleanup WHERE service_id=? AND superseded=? "
                + ("AND month=? " if month is not None else "")
                + "ORDER BY created_at, message_id",
                (service_id, superseded, month) if month is not None else (service_id, superseded),
            )]

    def complete_schedule_cleanup(self, service_id: str, chat_id: int, message_id: int) -> None:
        with self._connection(notify=False) as connection:
            connection.execute(
                "DELETE FROM pending_schedule_cleanup WHERE service_id=? AND chat_id=? AND message_id=?",
                (service_id, chat_id, message_id),
            )

    def mark_schedule_publication_stale(self, service_id: str, plan: dict) -> bool:
        """Flag a partially edited publication without changing the approved schedule."""
        with self._connection() as connection:
            cursor = connection.execute(
                "UPDATE schedule_plans SET publication_stale = 1 "
                "WHERE service_id = ? AND month = ? AND chat_id = ? AND message_id = ?",
                (service_id, plan["month"], plan["chat_id"], plan["message_ids"][0]),
            )
            return cursor.rowcount == 1

    def save_schedule_publication(
        self, actor_id: int, service_id: str, plan: dict, *, chat_id: int | None,
        message_ids: list[int], thread_id: int | None,
        target_thread_id: int | None, baseline: dict, publication_format: str = "text",
        additional_publication: dict | None = None,
        max_publication: MaxSchedulePublication | None = None,
        max_preparation_failed_chat: int | None = None,
        telegram_signature: str | None = None,
        published_notes: dict | None = None,
        expected_draft: ScheduleDraftApproval | None = None,
    ) -> dict:
        """Store Telegram references without changing the approved schedule."""
        publication_fields = (
            "approved", "approved_at", "approved_tasks", "approved_days",
            "approved_slot_days", "approved_fixed_days", "approval_warnings",
            "chat_id", "message_ids", "thread_id", "target_thread_id", "baseline",
            "publication_format", "additional_publication",
        )
        with self._connection(notify=False) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service_editor(connection, actor_id, service_id)
            row = connection.execute(
                "SELECT * FROM schedule_plans WHERE service_id = ? AND month = ?",
                (service_id, plan["month"]),
            ).fetchone()
            current = self._schedule_plan(row)
            self.check_schedule_draft(current, expected_draft, connection=connection)
            if (current is None or current["approved"] is None
                    or any(current.get(key) != plan.get(key) for key in publication_fields)):
                raise ValueError("График изменился. Откройте предпросмотр заново.")
            queued_max = self._try_record_max_schedule(
                connection, service_id, plan["month"], max_publication,
                preparation_failed_chat=max_preparation_failed_chat,
                telegram_signature=telegram_signature,
            )
            if chat_id is not None:
                connection.execute(
                    "UPDATE schedule_plans SET chat_id = ?, message_id = ?, telegram_approved_at = approved_at, "
                    "message_ids_json = ?, thread_id = ?, target_thread_id = ?, publication_format = ?, "
                    "additional_publication_json = ?, telegram_publication_signature = ?, "
                    "baseline_json = ?, publication_stale = CASE WHEN updated_at = ? "
                    "THEN 0 ELSE publication_stale END "
                    "WHERE service_id = ? AND month = ?",
                    (chat_id, message_ids[0], json.dumps(message_ids), thread_id, target_thread_id,
                     publication_format,
                     json.dumps(additional_publication) if additional_publication else None,
                     telegram_signature, json.dumps(baseline, ensure_ascii=False),
                     plan["updated_at"], service_id, plan["month"]),
                )
                self._consume_schedule_cleanup(connection, service_id, plan["month"], chat_id,
                                               message_ids, additional_publication)
                self._audit(connection, actor_id, "schedule_plan_published", service_id,
                            {"month": plan["month"]})
            self._check_published_notes(connection, service_id, plan["month"], published_notes)
            result = self.get_schedule_plan(service_id, plan["month"], connection=connection)
            if chat_id is not None:
                self._retain_superseded_publications(connection, service_id, plan["month"], current, result)
        self._notify_schedule_saved()
        if not queued_max:
            result["max_queue_failed"] = True
        return result

    def reminded_readiness_ids(self, run_id: int) -> set[int]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT telegram_id FROM readiness_reminders WHERE run_id = ?",
                (run_id,),
            ).fetchall()
        return {row["telegram_id"] for row in rows}

    def mark_readiness_reminded(self, run_id: int, telegram_id: int) -> None:
        with self._connection(notify=False) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO readiness_reminders "
                "(run_id, telegram_id, sent_at) VALUES (?, ?, ?)",
                (run_id, telegram_id, _utc_now()),
            )

    def has_readiness_notice(
        self, service_id: str, month: str, kind: str
    ) -> bool:
        with self._connection() as connection:
            return connection.execute(
                "SELECT 1 FROM readiness_notices "
                "WHERE service_id = ? AND month = ? AND kind = ?",
                (service_id, month, kind),
            ).fetchone() is not None

    def set_readiness_deadline(self, run_id: int, deadline: str) -> bool:
        with self._connection() as connection:
            cursor = connection.execute(
                "UPDATE readiness_runs SET deadline = ? "
                "WHERE id = ? AND status = 'open'",
                (deadline, run_id),
            )
        return cursor.rowcount > 0

    def record_readiness_answer(
        self,
        poll_id: str,
        telegram_id: int,
        username: str,
        full_name: str,
        dates: list[str] | None,
    ) -> bool | None:
        """Ответ в опросе готовности; dates=None — голос отозван, [] —
        «Не смогу». None — это не опрос готовности; False — опрос закрыт."""
        _validate_positive_id(telegram_id, "telegram_id")
        with self._connection(actor=telegram_id, origin="vote", notify=False) as connection:
            connection.execute("BEGIN IMMEDIATE")
            run = connection.execute(
                "SELECT id, status, service_id FROM readiness_runs WHERE poll_id = ?",
                (poll_id,),
            ).fetchone()
            if run is None:
                return None
            if run["status"] != "open":
                return False
            if dates is None:
                if connection.projected:
                    from .personal_delivery import record_withdrawal
                    record_withdrawal(self, connection, run, telegram_id)
                connection.execute(
                    "DELETE FROM readiness_answers "
                    "WHERE run_id = ? AND telegram_id = ?",
                    (run["id"], telegram_id),
                )
                return True
            # Repeating the same options after a return is a fresh vote in
            # this account period. Retries within one period stay idempotent.
            new_period = connection.projected and connection.execute(
                "SELECT 1 FROM identity_votes v JOIN user_accounts a ON a.provider='telegram' "
                "AND a.external_id=? AND a.valid_to IS NULL "
                "WHERE v.kind='readiness' AND v.source_id=? AND v.telegram_id=? "
                "AND v.account_id IS NOT a.account_id "
                "AND EXISTS (SELECT 1 FROM memberships m WHERE m.user_id=a.user_id "
                "AND m.service_id=v.service_id AND m.state='active')",
                (str(telegram_id), str(run["id"]), telegram_id),
            ).fetchone() is not None
            now = _utc_now()
            if connection.projected and not new_period:
                from .personal_delivery import previous_membership_answer

                previous = previous_membership_answer(connection, run, telegram_id)
                if previous is not None:
                    new_period = True
                    # The account and options can be unchanged. Ensure this
                    # new observation is recorded even with a frozen clock.
                    if previous == now:
                        now = (datetime.fromisoformat(now) + timedelta(microseconds=1)).isoformat()
            # The projection sees this authenticated live write on this
            # connection only. A server clock change cannot move it to an
            # earlier account interval. Rehearsals still use historical time.
            connection.new_ballot_period = new_period
            connection.live_ballot = (run["service_id"], "readiness", str(run["id"]), telegram_id)
            connection.execute(
                """
                INSERT INTO readiness_answers (
                    run_id, telegram_id, username, full_name, dates_json,
                    answered_at, username_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, telegram_id) DO UPDATE SET
                    username = excluded.username,
                    full_name = excluded.full_name,
                    dates_json = excluded.dates_json,
                    answered_at = CASE WHEN ? OR readiness_answers.dates_json != excluded.dates_json
                        THEN excluded.answered_at ELSE readiness_answers.answered_at END,
                    username_seen_at = excluded.username_seen_at
                """,
                (
                    run["id"], telegram_id, (username or "").lstrip("@"),
                    full_name or "", json.dumps(sorted(dates)), now, now, new_period,
                ),
            )
        return True

    def list_readiness_answers(self, run_id: int) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT telegram_id, username, full_name, dates_json, "
                "answered_at FROM readiness_answers WHERE run_id = ? "
                "ORDER BY answered_at, rowid",
                (run_id,),
            ).fetchall()
        return [
            {**dict(row), "dates": json.loads(row["dates_json"])}
            for row in rows
        ]

    def claim_readiness_notice(
        self, service_id: str, month: str, kind: str
    ) -> bool:
        """True — уведомление этого вида за месяц ещё не отправлялось."""
        with self._connection(notify=False) as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO readiness_notices "
                "(service_id, month, kind, sent_at) VALUES (?, ?, ?, ?)",
                (service_id, month, kind, _utc_now()),
            )
        return cursor.rowcount > 0

    def release_readiness_notice(
        self, service_id: str, month: str, kind: str
    ) -> None:
        with self._connection(notify=False) as connection:
            connection.execute(
                "DELETE FROM readiness_notices "
                "WHERE service_id = ? AND month = ? AND kind = ?",
                (service_id, month, kind),
            )

    @staticmethod
    def _require_super_admin(
        connection: sqlite3.Connection, actor_id: int
    ) -> None:
        if connection.execute(
            "SELECT 1 FROM super_admins WHERE telegram_id = ?",
            (actor_id,),
        ).fetchone() is None:
            raise PermissionError("Операция доступна только супер-администратору")

    @staticmethod
    def _require_service(
        connection: sqlite3.Connection, service_id: str
    ) -> None:
        if connection.execute(
            "SELECT 1 FROM services WHERE id = ? AND archived = 0",
            (service_id,),
        ).fetchone() is None:
            raise ValueError(f"Неизвестное служение: {service_id}")

    def require_active_service_editor(self, actor_id: int, service_id: str, *, connection=None) -> None:
        with nullcontext(connection) if connection is not None else self._connection(notify=False) as db:
            if connection is None:
                db.execute("BEGIN")
            self._require_service_editor(db, actor_id, service_id)
            if not db.execute(
                "SELECT 1 FROM services WHERE id=? AND enabled=1 AND archived=0", (service_id,),
            ).fetchone():
                raise PermissionError

    @staticmethod
    def _require_service_editor(
        connection: sqlite3.Connection, actor_id: int, service_id: str
    ) -> None:
        is_super_admin = connection.execute(
            "SELECT 1 FROM super_admins WHERE telegram_id = ?",
            (actor_id,),
        ).fetchone()
        is_service_admin = connection.execute(
            "SELECT 1 FROM service_admins "
            "WHERE telegram_id = ? AND service_id = ?",
            (actor_id, service_id),
        ).fetchone()
        if is_super_admin is None and is_service_admin is None:
            raise PermissionError(
                "Настройки доступны супер-администратору и администратору служения"
            )

    @staticmethod
    def _audit(
        connection: sqlite3.Connection,
        actor_id: int,
        action: str,
        service_id: str | None,
        details: dict,
    ) -> None:
        if isinstance(connection, _RegistryConnection):
            connection.audit_actor, connection.audit_action = actor_id, action
        connection.execute(
            "INSERT INTO configuration_audit "
            "(actor_id, action, service_id, details_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                actor_id, action, service_id,
                json.dumps(details, ensure_ascii=False, sort_keys=True),
                _utc_now(),
            ),
        )

    # Event notes are authored against a Sunday and published as an immutable
    # snapshot; changing a draft never changes what reminder renderers read.
    @staticmethod
    def _event_note_sunday(value: str | date) -> str:
        from .event_notes import validate_event_sunday
        return validate_event_sunday(value).isoformat()

    @staticmethod
    def _event_note_text(body: str) -> str:
        from .event_notes import validate_event_note_text
        return validate_event_note_text(body)

    @staticmethod
    def _check_event_note_revision(connection, sunday, expected_revision):
        row = connection.execute(
            "SELECT revision FROM event_notes WHERE event_sunday=?", (sunday,),
        ).fetchone()
        actual = row["revision"] if row else 0
        if expected_revision is not None and actual != expected_revision:
            raise ValueError("Заметка изменилась. Откройте её заново.")

    @staticmethod
    def _event_note_dict(row) -> dict | None:
        if row is None:
            return None
        result = dict(row)
        result["draft_targets"] = json.loads(
            result.pop("draft_targets_json")
        )
        published = result.pop("published_targets_json")
        result["published_targets"] = (
            json.loads(published) if published is not None else None
        )
        result["published"] = result["published_body"] is not None
        result["source_service_id"] = "assembly"
        return result

    def get_event_note(self, event_sunday: str | date) -> dict | None:
        sunday = self._event_note_sunday(event_sunday)
        with self._connection(notify=False) as connection:
            row = connection.execute(
                "SELECT * FROM event_notes WHERE event_sunday = ?", (sunday,)
            ).fetchone()
        return self._event_note_dict(row)

    def list_event_notes(self) -> list[dict]:
        with self._connection(notify=False) as connection:
            rows = connection.execute(
                "SELECT * FROM event_notes "
                "ORDER BY event_sunday DESC"
            ).fetchall()
        return [self._event_note_dict(row) for row in rows]

    def save_event_note_draft(
        self,
        actor_id: int,
        event_sunday: str | date,
        body: str,
        targets: list[str] | None = None,
        *,
        expected_revision: int | None = None,
    ) -> dict:
        _validate_positive_id(actor_id, "actor_id")
        sunday = self._event_note_sunday(event_sunday)
        body = self._event_note_text(body)
        if targets is not None:
            if (
                not isinstance(targets, (list, tuple))
                or not targets
                or any(not isinstance(service_id, str) or not service_id
                       for service_id in targets)
            ):
                raise ValueError("Выберите хотя бы одно служение.")
            targets = list(dict.fromkeys(targets))
        now = _utc_now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service_editor(connection, actor_id, "assembly")
            self._check_event_note_revision(connection, sunday, expected_revision)
            if targets is not None:
                available = {
                    row["id"] for row in connection.execute(
                        "SELECT id FROM services WHERE archived=0 AND enabled=1"
                    )
                }
                if not set(targets) <= available:
                    raise ValueError("Выбрано неизвестное или отключённое служение.")
            connection.execute(
                "INSERT INTO event_notes "
                "(event_sunday, draft_body, draft_targets_json, updated_by, "
                "updated_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(event_sunday) DO UPDATE SET "
                "draft_body=excluded.draft_body, "
                "draft_targets_json=excluded.draft_targets_json, "
                "updated_by=excluded.updated_by, updated_at=excluded.updated_at, "
                "revision=event_notes.revision+1",
                (
                    sunday, body,
                    json.dumps(targets, ensure_ascii=False),
                    actor_id, now,
                ),
            )
            self._audit(
                connection, actor_id, "event_note_draft", "assembly",
                {"event_sunday": sunday},
            )
        return self.get_event_note(sunday)

    def publish_event_note(
        self, actor_id: int, event_sunday: str | date, *,
        expected_revision: int | None = None,
    ) -> dict:
        _validate_positive_id(actor_id, "actor_id")
        sunday = self._event_note_sunday(event_sunday)
        now = _utc_now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service_editor(connection, actor_id, "assembly")
            self._check_event_note_revision(connection, sunday, expected_revision)
            row = connection.execute(
                "SELECT draft_body, draft_targets_json FROM event_notes "
                "WHERE event_sunday = ?", (sunday,),
            ).fetchone()
            if row is None or not row["draft_body"].strip():
                raise ValueError("Сначала сохраните текст заметки.")
            connection.execute(
                "UPDATE event_notes SET published_body=draft_body, "
                "published_targets_json=draft_targets_json, published_by=?, "
                "published_send_at=draft_send_at, published_at=?, "
                "revision=revision+1 WHERE event_sunday=?",
                (actor_id, now, sunday),
            )
            self._audit(
                connection, actor_id, "event_note_publish", "assembly",
                {"event_sunday": sunday},
            )
        return self.get_event_note(sunday)

    def unpublish_event_note(
        self, actor_id: int, event_sunday: str | date, *,
        expected_revision: int | None = None,
    ) -> bool:
        _validate_positive_id(actor_id, "actor_id")
        sunday = self._event_note_sunday(event_sunday)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service_editor(connection, actor_id, "assembly")
            self._check_event_note_revision(connection, sunday, expected_revision)
            cursor = connection.execute(
                "UPDATE event_notes SET published_body=NULL, "
                "published_targets_json=NULL, published_by=NULL, "
                "published_send_at=NULL, published_at=NULL, "
                "revision=revision+1 WHERE event_sunday=? "
                "AND published_body IS NOT NULL",
                (sunday,),
            )
            if cursor.rowcount:
                self._audit(
                    connection, actor_id, "event_note_unpublish", "assembly",
                    {"event_sunday": sunday},
                )
        return cursor.rowcount > 0

    def set_event_note_send_at(
        self, actor_id: int, event_sunday: str | date, send_at: str | None,
        *, expected_revision: int | None = None,
    ) -> dict:
        _validate_positive_id(actor_id, "actor_id")
        sunday = self._event_note_sunday(event_sunday)
        if send_at is not None:
            try:
                parsed = datetime.fromisoformat(send_at)
            except (TypeError, ValueError):
                raise ValueError("Укажите дату и время в формате ДД.ММ.ГГГГ ЧЧ:ММ.") from None
            if (parsed.tzinfo is not None or parsed.second or parsed.microsecond
                    or parsed.isoformat(timespec="minutes") != send_at
                    or parsed.date() > date.fromisoformat(sunday)):
                raise ValueError("Время отправки должно быть не позднее дня собрания.")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_service_editor(connection, actor_id, "assembly")
            self._check_event_note_revision(connection, sunday, expected_revision)
            cursor = connection.execute(
                "UPDATE event_notes SET draft_send_at=?, updated_by=?, updated_at=?, "
                "revision=revision+1 WHERE event_sunday=?",
                (send_at, actor_id, _utc_now(), sunday),
            )
            if not cursor.rowcount:
                raise ValueError("Сначала сохраните текст заметки.")
            self._audit(connection, actor_id, "event_note_schedule", "assembly",
                        {"event_sunday": sunday})
        return self.get_event_note(sunday)

    def event_note_was_delivered(self, event_sunday: str, service_id: str) -> bool:
        with self._connection(notify=False) as connection:
            return connection.execute(
                "SELECT 1 FROM event_note_deliveries "
                "WHERE event_sunday=? AND service_id=?",
                (event_sunday, service_id),
            ).fetchone() is not None

    def mark_event_note_delivered(self, event_sunday: str, service_id: str) -> None:
        with self._connection() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO event_note_deliveries "
                "(event_sunday, service_id, delivered_at) VALUES (?, ?, ?)",
                (event_sunday, service_id, _utc_now()),
            )

    def event_note_expiry_alerted(self, event_sunday: str, service_id: str) -> bool:
        with self._connection(notify=False) as connection:
            return connection.execute(
                "SELECT 1 FROM event_note_expiry_alerts "
                "WHERE event_sunday=? AND service_id=?",
                (event_sunday, service_id),
            ).fetchone() is not None

    def mark_event_note_expiry_alerted(self, event_sunday: str, service_id: str) -> None:
        with self._connection() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO event_note_expiry_alerts "
                "(event_sunday, service_id) VALUES (?, ?)",
                (event_sunday, service_id),
            )

    def resolve_event_note(self, service_id: str, event_sunday: str | date, *,
                           include_scheduled: bool = True) -> str:
        """Return the published note for a service without changing registry state."""
        sunday = self._event_note_sunday(event_sunday)
        with self._connection(notify=False) as connection:
            row = connection.execute(
                "SELECT published_body, published_targets_json, published_send_at "
                "FROM event_notes WHERE event_sunday = ?",
                (sunday,),
            ).fetchone()
        if (row is None or row["published_body"] is None
                or (row["published_send_at"] and not include_scheduled)):
            return ""
        targets = (
            json.loads(row["published_targets_json"])
            if row["published_targets_json"] is not None
            else None
        )
        return (
            row["published_body"]
            if targets is None or service_id in targets
            else ""
        )


def _move_contact(
    connection: sqlite3.Connection, row, service_id: str, task: str
) -> None:
    """Переносит привязку под (service_id, task), не теряя людей.

    Если та же привязка (тот же человек с тем же именем) уже есть — старая
    строка удаляется как дубль. Если под целевой задачей то же имя
    принадлежит другому человеку или этот человек записан под другим
    именем, старая строка остаётся как есть: ничья привязка не удаляется.
    """
    conflict = connection.execute(
        "SELECT telegram_id, name FROM responsible_contacts "
        "WHERE service_id = ? AND task = ? "
        "AND (telegram_id = ? OR name = ?)",
        (service_id, task, row["telegram_id"], row["name"]),
    ).fetchall()
    if any(
        (item["telegram_id"], item["name"])
        != (row["telegram_id"], row["name"])
        for item in conflict
    ):
        return
    if conflict:
        connection.execute(
            "DELETE FROM responsible_contacts WHERE service_id = ? "
            "AND task = ? AND telegram_id = ?",
            (row["service_id"], row["task"], row["telegram_id"]),
        )
        return
    connection.execute(
        "UPDATE responsible_contacts SET service_id = ?, task = ? "
        "WHERE service_id = ? AND task = ? AND telegram_id = ?",
        (service_id, task, row["service_id"], row["task"], row["telegram_id"]),
    )


def _move_user_text(
    connection: sqlite3.Connection, text_id: int, service_id: str, task: str
) -> None:
    """Переносит личный текст под (service_id, task) вместе с правилами.

    Текст переезжает только вслед за привязкой пользователя к целевой
    задаче (_move_contact выполняется раньше): иначе текст и правила
    остаются рядом со своей привязкой под старым названием. Если у
    пользователя уже есть текст под целевой задачей, правила переходят к
    нему (свой текст сохраняется, если у цели его нет), а старая запись
    удаляется.
    """
    row = connection.execute(
        "SELECT * FROM user_reminder_texts WHERE id = ?", (text_id,)
    ).fetchone()
    if connection.execute(
        "SELECT 1 FROM responsible_contacts "
        "WHERE service_id = ? AND task = ? AND telegram_id = ?",
        (service_id, task, row["actor_id"]),
    ).fetchone() is None:
        return
    target = connection.execute(
        "SELECT id, body FROM user_reminder_texts "
        "WHERE actor_id = ? AND service_id = ? AND task = ? AND id != ?",
        (row["actor_id"], service_id, task, text_id),
    ).fetchone()
    if target is None:
        connection.execute(
            "UPDATE user_reminder_texts SET service_id = ?, task = ? "
            "WHERE id = ?",
            (service_id, task, text_id),
        )
        return
    connection.execute(
        "UPDATE user_reminder_schedules SET text_id = ? WHERE text_id = ?",
        (target["id"], text_id),
    )
    if target["body"] is None and row["body"] is not None:
        connection.execute(
            "UPDATE user_reminder_texts SET body = ? WHERE id = ?",
            (row["body"], target["id"]),
        )
    connection.execute(
        "DELETE FROM user_reminder_texts WHERE id = ?", (text_id,)
    )


def _validate_positive_id(value: int, field: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field} должен быть положительным целым числом")


def normalize_member_name(name) -> str:
    """Имя нового участника, введённое вручную: пробелы схлопываются,
    1–60 символов. Имена из графика и «Списков» хранятся как записаны."""
    name = " ".join(name.split()) if isinstance(name, str) else ""
    if not name or len(name) > 60 or "\x00" in name:
        raise ValueError("Имя участника: от 1 до 60 символов.")
    return name


def _week_tasks(row) -> list[str] | None:
    """Задачи человека «в одну неделю»; None — как у служения."""
    value = row["week_tasks_json"]
    return None if value is None else json.loads(value)


def _current_month() -> str:
    today = datetime.now(timezone.utc).date()
    return f"{today.year:04d}-{today.month:02d}"


USERNAME_BINDING_DAYS = 30
# Лимит служений человека в месяц — от 0 до MONTH_LIMIT_MAX.
MONTH_LIMIT_MAX = 5


def _validate_month_limit(low, high) -> None:
    if (
        isinstance(low, bool) or not isinstance(low, int)
        or not 0 <= low <= MONTH_LIMIT_MAX
        or high is not None and (
            isinstance(high, bool) or not isinstance(high, int)
            or not low <= high <= MONTH_LIMIT_MAX
        )
    ):
        raise ValueError(
            f"Служений в месяц: от 0 до {MONTH_LIMIT_MAX}, минимум не больше "
            "максимума."
        )


def _member_limit(row) -> tuple[int, int | None] | None:
    """Личный лимит строки состава; None — как у служения."""
    if row["month_min"] is None:
        return None
    return (row["month_min"], row["month_max"])


def _username_binding_cutoff() -> str:
    """Привязка по @username ждёт не дольше USERNAME_BINDING_DAYS."""
    return (
        datetime.now(timezone.utc) - timedelta(days=USERNAME_BINDING_DAYS)
    ).isoformat()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _timestamp_after(first: str, second: str) -> bool:
    moments = [datetime.fromisoformat(value) for value in (first, second)]
    if any(moment.tzinfo is None for moment in moments):
        raise ValueError("У времени записи или утверждения отсутствует часовой пояс.")
    return moments[0] > moments[1]

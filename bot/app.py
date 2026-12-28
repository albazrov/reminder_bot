"""Сборка приложения: логгеры, PID-файл, scheduler, polling и обработчики."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import signal
import sqlite3
import stat
import tempfile
import time
from contextlib import AsyncExitStack, suppress
from dataclasses import replace as dataclass_replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods.base import TelegramMethod, TelegramType
from aiogram.types import MenuButtonWebApp, WebAppInfo
from aiohttp_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError
from apscheduler.jobstores.base import JobLookupError

if __package__:
    from . import reminder_edits, reminder_journal
    from .assignment_fields import (
        AssignmentFields, AssignmentFieldResolutionError, resolve_assignment_fields,
    )
    from .cli import CliArgs
    from .commands import sync_admin_commands
    from .config import (
        PROJECT_DIR,
        get_tz,
        load_credentials,
        load_schedule,
        load_templates,
        load_webapp_config,
        service_registry_path,
    )
    from .excel_parser import (
        ROLES,
        parse_people,
        parse_schedule,
        SheetEmptyError,
        SheetNotFoundError,
        ServiceEvent,
        ServiceAssignment,
        parse_workbook_service_events,
        parse_service_events,
        parse_service_rosters,
        resolve_assignments,
    )
    from .admin_report import ordinary_report_approval, pending_report_sends, report_text, send_admin_reports
    from .event_notes import EventNoteResolutionError, _source_sundays_for_event, resolve_event_note, send_scheduled_event_notes, source_sunday_for_event
    from .handlers import register, send_to_service_group
    from .logger import setup_loggers
    from .notifier import (
        TELEGRAM_TEXT_LIMIT,
        _notify_admin,
        _utf16_length,
        build_general_message,
        build_personal_message,
        build_personal_answer_kb,
        send_assignments,
    )
    from .presentation import (
        unambiguous_contacts,
        apply_replacements,
        display_name,
        format_informational_notes,
        format_task_assignments,
        format_assignment_group,
        group_task_labels,
        format_task_responsibles,
        person_label,
        personal_reminder_header,
        replacements_for_assignments,
        task_assignment_names,
        task_is_informational,
    )
    from .ui import plain_text, send_telegram_screen, visible_units
    from .secure_fs import open_private_directory
    from .month_summary import send_due_month_summaries
    from .personal_delivery import personal_accounts
    from .personal_reminders import personal_reminder_block_reason
    from .readiness import run_readiness_tick
    from .schedule_plan import (
        WEEKDAYS, _effective_plan_assignments, approved_range_week, approved_range_window, plan_events, range_assignment_roles,
    )
    from .scheduler import (
        add_service_reminder_jobs,
        build_scheduler,
        group_reminder_occurrence,
        group_reminder_period_offsets,
        in_reminder_period,
        is_reminder_event_date,
        reminder_occurrence,
        next_sunday_date,
        refresh_user_reminder_jobs as refresh_user_reminder_schedule_jobs,
        scheduled_reminder_date,
    )
    from .service_registry import DEFAULT_GROUP_TEMPLATE, ReplacementResolutionError, ServiceRegistry
    from .state import StateCache
    from .yandex_disk import RETRY_ATTEMPTS, RETRY_INTERVAL, download_public, source_version
    from .backup import (
        BackupManager,
        application_instance_lock,
        environment_name,
    )
else:  # pragma: no cover - поддержка запуска файла напрямую
    from bot.cli import CliArgs
    from bot.commands import sync_admin_commands
    from bot.config import (
        PROJECT_DIR,
        get_tz,
        load_credentials,
        load_schedule,
        load_templates,
        load_webapp_config,
        service_registry_path,
    )
    from bot.excel_parser import (
        ROLES,
        parse_people,
        parse_schedule,
        SheetEmptyError,
        SheetNotFoundError,
        ServiceEvent,
        ServiceAssignment,
        parse_workbook_service_events,
        parse_service_events,
        parse_service_rosters,
        resolve_assignments,
    )
    from bot.admin_report import ordinary_report_approval, pending_report_sends, report_text, send_admin_reports
    from bot.event_notes import EventNoteResolutionError, _source_sundays_for_event, resolve_event_note, send_scheduled_event_notes, source_sunday_for_event
    from bot import reminder_edits, reminder_journal
    from bot.assignment_fields import (
        AssignmentFields, AssignmentFieldResolutionError, resolve_assignment_fields,
    )
    from bot.handlers import register, send_to_service_group
    from bot.logger import setup_loggers
    from bot.notifier import (
        TELEGRAM_TEXT_LIMIT,
        _notify_admin,
        _utf16_length,
        build_general_message,
        build_personal_message,
        build_personal_answer_kb,
        send_assignments,
    )
    from bot.presentation import (
        unambiguous_contacts,
        apply_replacements,
        display_name,
        format_informational_notes,
        format_task_assignments,
        format_assignment_group,
        group_task_labels,
        format_task_responsibles,
        person_label,
        personal_reminder_header,
        replacements_for_assignments,
        task_assignment_names,
        task_is_informational,
    )
    from bot.ui import send_telegram_screen, visible_units
    from bot.secure_fs import open_private_directory
    from bot.month_summary import send_due_month_summaries
    from bot.personal_delivery import personal_accounts
    from bot.personal_reminders import personal_reminder_block_reason
    from bot.readiness import run_readiness_tick
    from bot.schedule_plan import (
        WEEKDAYS, _effective_plan_assignments, approved_range_week, approved_range_window, plan_events, range_assignment_roles,
    )
    from bot.scheduler import (
        add_service_reminder_jobs,
        build_scheduler,
        group_reminder_occurrence,
        group_reminder_period_offsets,
        in_reminder_period,
        is_reminder_event_date,
        reminder_occurrence,
        next_sunday_date,
        refresh_user_reminder_jobs as refresh_user_reminder_schedule_jobs,
        scheduled_reminder_date,
    )
    from bot.service_registry import DEFAULT_GROUP_TEMPLATE, ReplacementResolutionError, ServiceRegistry
    from bot.state import StateCache
    from bot.yandex_disk import RETRY_ATTEMPTS, RETRY_INTERVAL, download_public, source_version
    from bot.backup import (
        BackupManager,
        application_instance_lock,
        environment_name,
    )


UPCOMING_EVENTS_CACHE_SECONDS = 300
# «Мои служения» и обзор ответственных — ближайшие недели.
UPCOMING_WEEKS_DEFAULT = 6


def _next_sunday_in_tz(tz) -> date:
    return next_sunday_date(datetime.now(tz).date())


def _pid_path(shm_dir: Path) -> Path:
    return shm_dir / "reminder_bot_bot.pid"


def _current_process_starttime() -> str:
    stat_fields = (
        Path("/proc/self/stat")
        .read_text(encoding="utf-8")
        .rsplit(")", 1)[1]
        .split()
    )
    return stat_fields[19]


def _open_directory_without_symlinks(path: Path) -> int:
    return open_private_directory(path)


def _write_pid(path: Path) -> None:
    directory_fd = _open_directory_without_symlinks(path.parent)
    pid_fd = -1
    created = False
    try:
        pid_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        pid_fd = os.open(path.name, pid_flags, 0o600, dir_fd=directory_fd)
        created = True
        try:
            os.fchmod(pid_fd, 0o600)
            with os.fdopen(pid_fd, "w", encoding="utf-8") as pid_file:
                pid_fd = -1
                pid_file.write(f"{os.getpid()}:{_current_process_starttime()}")
        except BaseException:
            if created:
                os.unlink(path.name, dir_fd=directory_fd)
            raise
    finally:
        if pid_fd >= 0:
            os.close(pid_fd)
        os.close(directory_fd)


def _remove_pid_if_owned(path: Path) -> None:
    directory_fd = _open_directory_without_symlinks(path.parent)
    try:
        try:
            pid_fd = os.open(
                path.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
        except FileNotFoundError:
            return
        try:
            pid_stat = os.fstat(pid_fd)
            if (
                not stat.S_ISREG(pid_stat.st_mode)
                or pid_stat.st_uid != os.geteuid()
                or stat.S_IMODE(pid_stat.st_mode) != 0o600
            ):
                return
            with os.fdopen(pid_fd, "r", encoding="utf-8") as pid_file:
                pid_fd = -1
                if pid_file.read().strip() != (
                    f"{os.getpid()}:{_current_process_starttime()}"
                ):
                    return
        finally:
            if pid_fd >= 0:
                os.close(pid_fd)
        os.unlink(path.name, dir_fd=directory_fd)
    finally:
        os.close(directory_fd)


def _reschedule_open_polls(registry, schedule_close, logger) -> None:
    """Таймеры итога открытых опросов замены после перезапуска.

    Сбой одного таймера не мешает запуску: запрос остаётся открытым,
    замену можно назначить через /change."""
    for poll in registry.list_open_replacement_polls():
        try:
            schedule_close(
                poll["poll_id"], datetime.fromisoformat(poll["deadline"])
            )
        except Exception:
            logger.exception(
                "Не удалось поставить таймер опроса замены %s", poll["poll_id"]
            )


TELEGRAM_RETRY_FIRST_DELAY = 5
TELEGRAM_RETRY_MAX_DELAY = 300


async def _retry_delays():
    """Паузы между повторами: 5 с, затем вдвое больше, но не дольше 5 минут."""
    delay = TELEGRAM_RETRY_FIRST_DELAY
    while True:
        await asyncio.sleep(delay)
        delay = min(delay * 2, TELEGRAM_RETRY_MAX_DELAY)
        yield


class _TelegramProxySession(AiohttpSession):
    async def make_request(
        self, bot: Bot, method: TelegramMethod[TelegramType], timeout: int | None = None
    ) -> TelegramType:
        try:
            return await super().make_request(bot, method, timeout=timeout)
        except (ProxyConnectionError, ProxyError, ProxyTimeoutError) as exc:
            raise TelegramNetworkError(
                method=method, message=f"Ошибка соединения с прокси ({type(exc).__name__})"
            ) from None


async def _wait_for_telegram(bot: Bot, logger) -> bool:
    """Ждёт, пока Telegram ответит на getMe.

    aiogram вызывает getMe в начале start_polling без повторов: сбой DNS после
    перезагрузки сервера или 502 от Telegram иначе завершает процесс.
    Обработчики SIGTERM/SIGINT aiogram ставит только в start_polling, поэтому
    на время ожидания стоп-сигнал обрабатывается здесь. Возвращает False,
    если пришёл сигнал остановки.
    """
    if not callable(getattr(bot, "me", None)):
        return True

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    installed = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        with suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
    stop_wait = asyncio.create_task(stop.wait())
    delay = TELEGRAM_RETRY_FIRST_DELAY
    try:
        while True:
            request = asyncio.create_task(bot.me())
            await asyncio.wait({request, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
            if stop.is_set():
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
                return False
            try:
                request.result()
                return True
            except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter) as exc:
                logger.warning("Telegram недоступен при запуске, повторим: %s", exc)
                pause = delay
                if isinstance(exc, TelegramRetryAfter):
                    pause = max(pause, exc.retry_after)
            await asyncio.wait({stop_wait}, timeout=pause)
            if stop.is_set():
                return False
            delay = min(delay * 2, TELEGRAM_RETRY_MAX_DELAY)
    finally:
        stop_wait.cancel()
        for sig in installed:
            loop.remove_signal_handler(sig)


async def _configure_webapp_menu(bot: Bot, project_dir: Path, logger) -> None:
    config_candidates = (
        project_dir / "reminder_bot_webapp_config.json",
        project_dir / "webapp_config.json",
    )
    if not any(path.is_file() for path in config_candidates):
        return
    try:
        config = load_webapp_config(project_dir)
    except (OSError, RuntimeError, ValueError):
        logger.exception("Не удалось загрузить конфигурацию Telegram Web App")
        return
    if config.public_url is None:
        return
    try:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="Открыть приложение",
                web_app=WebAppInfo(url=config.public_url),
            )
        )
    except TelegramAPIError:
        logger.exception("Не удалось настроить кнопку Telegram Web App")


def _existing_pid_process_status(path: Path) -> tuple[str, bool] | None:
    directory_fd = _open_directory_without_symlinks(path.parent)
    try:
        try:
            pid_fd = os.open(
                path.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
        except FileNotFoundError:
            return None
        except OSError:
            return None
        try:
            pid_stat = os.fstat(pid_fd)
            if (
                not stat.S_ISREG(pid_stat.st_mode)
                or pid_stat.st_uid != os.geteuid()
                or pid_stat.st_nlink != 1
                or stat.S_IMODE(pid_stat.st_mode) & 0o022
            ):
                return None
            content_bytes = os.read(pid_fd, 129)
            if len(content_bytes) > 128:
                return None
            content = content_bytes.decode("ascii").strip()
        except UnicodeDecodeError:
            return None
        finally:
            os.close(pid_fd)
    finally:
        os.close(directory_fd)

    pid, separator, starttime = content.partition(":")
    if not separator or not pid.isdigit() or not starttime.isdigit():
        return None

    try:
        process_fields = (
            Path(f"/proc/{pid}/stat")
            .read_text(encoding="utf-8")
            .rsplit(")", 1)[1]
            .split()
        )
    except FileNotFoundError:
        return pid, False
    except PermissionError:
        return None
    running = (
        len(process_fields) > 19
        and process_fields[0] != "Z"
        and process_fields[19] == starttime
    )
    return pid, running


def _build_state(
    assignments: dict[str, dict], group_chat_id: int | None = None
) -> dict:
    return {
        "sunday_date": None,
        "group_chat_id": group_chat_id,
        "general_message_id": None,
        "general_sent": False,
        "general_text": None,
        "complete": False,
        "participants": {
            role: {
                "name": info["name"],
                "username": info["username"],
                "tg_id": info["tg_id"],
                "is_informational": bool(
                    info.get("is_informational", False)
                ),
                "delivered": False,
                "notification_skipped": False,
                "confirmed": False,
                "message_id": None,
                "chat_id": None,
            }
            for role, info in assignments.items()
        },
    }


def _merge_week_state(
    previous: dict | None,
    current: dict,
    group_chat_id: int | None = None,
    legacy_group_chat_id: int | None = None,
) -> dict:
    if not previous or previous.get("sunday_date") != current["sunday_date"]:
        return current

    if group_chat_id is None:
        group_chat_id = current.get("group_chat_id")
    old_group_chat_id = previous.get("group_chat_id")
    if old_group_chat_id is None:
        old_group_chat_id = legacy_group_chat_id
    current["group_chat_id"] = group_chat_id
    same_group_chat = old_group_chat_id == group_chat_id
    if same_group_chat:
        current["general_message_id"] = previous.get("general_message_id")
        current["general_sent"] = previous.get(
            "general_sent", previous.get("general_message_id") is not None
        )
        current["general_text"] = previous.get("general_text")
    old_participants = previous.get("participants", {})
    for role, participant in current["participants"].items():
        old = old_participants.get(role, {})
        if old.get("tg_id") == participant["tg_id"]:
            old_participant_group_chat_id = old.get("group_chat_id")
            if old_participant_group_chat_id is None:
                old_participant_group_chat_id = old_group_chat_id
            same_participant_group = (
                old_participant_group_chat_id == group_chat_id
            )
            participant["delivered"] = old.get(
                "delivered", old.get("message_id") is not None
            )
            participant["notification_skipped"] = old.get(
                "notification_skipped", False
            )
            participant["message_id"] = old.get("message_id")
            participant["chat_id"] = old.get("chat_id")
            participant["group_chat_id"] = group_chat_id
            participant["confirmed"] = old.get("confirmed", False)
            participant["group_update_sent"] = (
                old.get("group_update_sent", False)
                if same_participant_group
                else False
            )
            if not same_participant_group:
                participant["group_update_persisted"] = False
    return current


async def _download_schedule(
    public_url: str,
    path: Path,
    logger: logging.Logger,
    *,
    backup_manager: BackupManager | None = None,
    cache_dir: Path | None = None,
    **options: Any,
) -> Path:
    if cache_dir is not None:
        options.update(
            cache_dir=cache_dir,
            validate=lambda candidate: parse_workbook_service_events(candidate, logger),
        )
    await download_public(public_url, path, logger, **options)
    if backup_manager is not None:
        try:
            await backup_manager.queue_schedule_download(path)
        except Exception as exc:
            logger.exception("Не удалось сохранить постоянную копию Excel")
            await backup_manager.report_failure(
                "schedule-copy",
                "Не удалось сохранить постоянную копию Excel: "
                f"{type(exc).__name__}: {exc}",
            )
            await backup_manager.check_storage()
    return path


async def _prepare_test_notification_previews(
    credentials,
    templates: dict,
    shm_dir: Path,
    tz,
    debug_logger,
    backup_manager: BackupManager | None = None,
) -> dict:
    sunday_date = _next_sunday_in_tz(tz)
    debug_dir = shm_dir / "debug"
    directory_fd = open_private_directory(debug_dir, create=True)
    os.close(directory_fd)

    file_fd, file_name = tempfile.mkstemp(
        prefix=f"schedule-{sunday_date:%Y%m%d}-",
        suffix=".xlsx",
        dir=debug_dir,
    )
    os.close(file_fd)
    xlsx_path = Path(file_name)
    try:
        await _download_schedule(
            credentials.yandex_public_url,
            xlsx_path,
            debug_logger,
            attempts=1,
            interval=0,
            backup_manager=backup_manager,
            cache_dir=shm_dir / "schedule-source",
        )
        schedule = parse_schedule(xlsx_path, sunday_date, debug_logger)
        people = parse_people(xlsx_path, debug_logger)
        issues = [
            f"На {sunday_date:%d.%m.%Y} не найдено назначение для роли «{role}»"
            for role in ROLES
            if role not in schedule
        ]
        assignments = resolve_assignments(
            schedule, people, debug_logger, issues
        )
        sunday_str = sunday_date.strftime("%d.%m.%Y")
        return {
            "sunday_date": sunday_date,
            "group_text": build_general_message(
                assignments, templates, sunday_str
            ),
            "personal_messages": [
                (
                    role,
                    info["name"],
                    build_personal_message(role, info, templates, sunday_str),
                )
                for role, info in assignments.items()
                if info.get("tg_id")
            ],
            "issues": issues,
        }
    finally:
        xlsx_path.unlink(missing_ok=True)


async def _download_backup_schedule(
    public_url: str,
    path: Path,
    logger: logging.Logger,
    *,
    shm_dir: Path | None = None,
    registry: ServiceRegistry | None = None,
) -> None:
    options = {}
    if shm_dir is not None:
        options = {
            "cache_dir": shm_dir / "schedule-source",
            "validate": lambda candidate: parse_workbook_service_events(candidate, logger),
        }
    await download_public(
        public_url,
        path,
        logger,
        attempts=RETRY_ATTEMPTS,
        interval=RETRY_INTERVAL,
        **options,
    )
    if registry is not None:
        await _refresh_schedule_reference_data(
            registry, public_url, path, logger,
            shm_dir / "schedule-source" if shm_dir is not None else None,
        )


async def _refresh_schedule_reference_data(
    registry, public_url: str, path: Path, logger, cache_dir: Path | None = None,
) -> None:
    services = registry.service_catalog()
    events = await asyncio.to_thread(parse_workbook_service_events, path, logger, services)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    current = source_version(public_url, cache_dir) if cache_dir is not None else None
    if current is not None and current != digest:
        logger.info("Устаревший результат обновления Excel пропущен")
        return
    notes = [
        [event.service_id, event.event_date.isoformat(), item.task, item.name]
        for event in events for item in event.assignments if item.is_informational
    ]
    source_key = hashlib.sha256(public_url.encode()).hexdigest()
    registry.save_schedule_notes(source_key, digest, notes)
    service_rows = registry.list_services()
    for index, service in enumerate(service_rows):
        assignments = _service_event_assignments([
            event for event in events if event.service_id == service["id"]
        ])
        if index == 0:
            _sync_rosters_and_contacts(
                registry, path, service["id"], assignments, services, logger, None
            )
        else:
            try:
                registry.ensure_member_contacts(service["id"], assignments)
            except Exception:
                logger.exception("Не удалось дополнить привязки участников служения %s", service["id"])


def _saved_note_events(registry, public_url: str, first: date, last: date) -> list:
    return _saved_note_events_by_key(registry, hashlib.sha256(public_url.encode()).hexdigest(), first, last)


def _saved_note_events_by_key(registry, source_key: str, first: date, last: date) -> list:
    notes = registry.get_schedule_notes(source_key)
    return [
        ServiceEvent(service, date.fromisoformat(day), (
            ServiceAssignment(task, name, is_informational=True),
        ))
        for service, day, task, name in notes
        if first.isoformat() <= day <= last.isoformat()
    ]


def _approved_service_events(
    registry, public_url: str, first: date, last: date, *,
    with_replacements: bool = True,
    service_ids: set[str] | None = None,
) -> list:
    notes = _saved_note_events(registry, public_url, first, last)
    one_off = {}
    events = _apply_bot_plans(notes, registry, first, last, approved_only=True, one_off=one_off)
    if service_ids is not None:
        events = [event for event in events if event.service_id in service_ids]
    for service_id in sorted({event.service_id for event in events}):
        registry.ensure_member_contacts(service_id, _service_event_assignments([
            event for event in events if event.service_id == service_id
        ]), one_off=one_off.get(service_id, ()))
    return _apply_event_replacements(events, registry) if with_replacements else events


async def _notify_super_admins(
    bot: Bot,
    service_registry: ServiceRegistry | None,
    message: str,
    debug_logger: logging.Logger,
    *,
    primary_admin_id: int | None = None,
    delivered_ids: set[int] | None = None,
) -> None:
    delivered_ids = delivered_ids if delivered_ids is not None else set()
    try:
        admins = (
            service_registry.list_admin_ids()
            if service_registry is not None else {}
        )
    except (sqlite3.Error, OSError, RuntimeError):
        debug_logger.exception(
            "Не удалось прочитать суперадминистраторов для уведомления о бэкапе"
        )
        admins = {}
    super_admin_ids = sorted(key for key, is_super in admins.items() if is_super)
    if not super_admin_ids and primary_admin_id is not None:
        debug_logger.warning(
            "Реестр суперадминистраторов недоступен или пуст; "
            "уведомление о бэкапе получит настроенный главный администратор"
        )
        super_admin_ids = [primary_admin_id]
    if not super_admin_ids:
        raise RuntimeError("В реестре не настроены суперадминистраторы")

    failed = False
    for telegram_id in super_admin_ids:
        if telegram_id in delivered_ids:
            continue
        if await _notify_admin(bot, telegram_id, message, debug_logger):
            delivered_ids.add(telegram_id)
        else:
            failed = True
    if failed:
        raise RuntimeError("Не удалось уведомить всех суперадминистраторов")


async def _load_service_task_assignments(
    credentials,
    shm_dir: Path,
    tz,
    service_id: str,
    debug_logger,
    only_date: date | None = None,
    *,
    return_event_found: bool = False,
    services=None,
    issues: list[str] | None = None,
    registry: ServiceRegistry | None = None,
    saved_notes_out: list | None = None,
    raw_out: dict | None = None,
    own_roster_only: bool = False,
    backup_manager: BackupManager | None = None,
    require_approved_plan: bool = False,
    source_sundays: set[str] | None = None,
    include_empty_approved_date: bool = False,
) -> dict[str, dict[str, object]] | tuple[dict[str, dict[str, object]], bool]:
    """Назначения служения из графика; issues пополняется предупреждениями.

    Люди с Telegram получают привязки к новым задачам графика из БД.
    Только явная загрузка Excel обновляет состав из «Списков».
    """
    sunday_date = only_date or _next_sunday_in_tz(tz)
    planned: list = []
    covered: set = set()
    one_off = {}
    if registry is not None and only_date is not None:
        planned, covered = _bot_plan_events(
            registry, only_date, only_date, service_id=service_id,
            source_sundays=source_sundays, one_off=one_off,
        )
    bot_plan = _covered(
        SimpleNamespace(service_id=service_id, event_date=only_date),
        covered,
    ) if only_date is not None else False
    if require_approved_plan and not bot_plan:
        # Нельзя заменять отсутствующий или недоступный утверждённый график
        # живым Excel при подготовке доставки.
        if return_event_found:
            return {}, False
        return {}
    if bot_plan:
        events = [
            event for event in planned
            if event.service_id == service_id and event.event_date == only_date
        ]
        # A saved reminder can be withdrawn only when the approved plan
        # covers this date, including an empty day after reapproval.
        event_found = bool(events) or include_empty_approved_date
        notes = _saved_note_events(
            registry, credentials.yandex_public_url, only_date, only_date
        )
        service_notes = [event for event in notes if event.service_id == service_id]
        if saved_notes_out is not None:
            saved_notes_out.extend(service_notes)
        events += service_notes
        result = _service_event_assignments(events)
        registry.ensure_member_contacts(service_id, result, one_off=one_off.get(service_id, ()))
        if raw_out is not None:
            raw_out.clear()
            raw_out.update(result)
        scoped_replacements = (
            {"source_sunday": next(iter(source_sundays))}
            if source_sundays is not None and len(source_sundays) == 1 else {}
        )
        result = apply_replacements(result, registry.list_replacements(
            service_id, only_date.isoformat(), **scoped_replacements,
        ))
        return (result, event_found) if return_event_found else result
    debug_dir = shm_dir / "debug"
    directory_fd = open_private_directory(debug_dir, create=True)
    os.close(directory_fd)
    file_fd, file_name = tempfile.mkstemp(
        prefix=f"schedule-tasks-{sunday_date:%Y%m%d}-",
        suffix=".xlsx",
        dir=debug_dir,
    )
    os.fchmod(file_fd, 0o600)
    os.close(file_fd)
    xlsx_path = Path(file_name)
    try:
        await _download_schedule(
            credentials.yandex_public_url,
            xlsx_path,
            debug_logger,
            attempts=1,
            interval=0,
            backup_manager=backup_manager,
            cache_dir=shm_dir / "schedule-source",
            force=own_roster_only,
        )
        events_by_service = parse_service_events(
            xlsx_path, sunday_date, debug_logger, services
        )
        service_events = events_by_service.get(service_id, [])
        event_found = any(
            event.event_date == sunday_date for event in service_events
        )
        selected = []
        for event in service_events:
            if only_date is not None and event.event_date != only_date:
                continue
            if issues is not None:
                issues.extend(event.issues)
            selected.append(event)
        result = _service_event_assignments(selected)
        if raw_out is not None:
            # Назначения из графика без замен: отчёт админам применяет
            # действующие замены сам при каждом обновлении.
            raw_out.clear()
            raw_out.update(result)
        if registry is not None:
            _sync_rosters_and_contacts(
                registry, xlsx_path, service_id, result, services,
                debug_logger, issues, own_roster_only,
            )
            if only_date is not None:
                # Замена на одну дату (этап 3.3) главнее графика. Без
                # only_date здесь имена за весь месяц — замены не применяются.
                result = apply_replacements(
                    result,
                    registry.list_replacements(service_id, only_date.isoformat()),
                )
        if return_event_found:
            return result, event_found
        return result
    finally:
        xlsx_path.unlink(missing_ok=True)


def _service_event_assignments(events: list) -> dict:
    assignments = {}
    for event in events:
        for assignment in event.assignments:
            info = assignments.setdefault(
                assignment.task, {"names": set(), "is_informational": True}
            )
            if assignment.name:
                info["names"].add(assignment.name)
            info["is_informational"] &= assignment.is_informational
    return {
        task: {"names": sorted(info["names"]), "is_informational": info["is_informational"]}
        for task, info in sorted(assignments.items())
    }


# Проблемы листа «Списки» в целом (неизвестное служение) — не одного
# служения: админ получает их с первым отправленным уведомлением дня.
SHEET_ISSUE_PREFIX = "«Списки»:"
_REPORTED_SHEET_ISSUES: dict[str, date] = {}


def _sync_rosters_and_contacts(
    registry: ServiceRegistry,
    xlsx_path: Path,
    service_id: str,
    assignments: dict,
    services,
    debug_logger,
    issues: list[str] | None,
    own_roster_only: bool = False,
) -> None:
    """Сбой «Списков» не мешает напоминаниям: он только записывается в лог.
    own_roster_only — сверка из бота (её запускает админ служения):
    обновляется состав только этого служения."""
    roster_issues: list[str] = []
    try:
        rosters = parse_service_rosters(
            xlsx_path, debug_logger, services, roster_issues
        )
        if own_roster_only:
            rosters = (
                {service_id: rosters[service_id]}
                if service_id in rosters else {}
            )
        registry.sync_service_rosters(rosters)
    except Exception:
        debug_logger.exception("Не удалось обновить состав служений из «Списков»")
    else:
        service = registry.get_service(service_id)
        prefixes = (SHEET_ISSUE_PREFIX,) + (
            (f"«Списки», {service['name']}:",) if service else ()
        )
        if issues is not None:
            issues.extend(
                issue for issue in roster_issues if issue.startswith(prefixes)
            )
    try:
        registry.ensure_member_contacts(service_id, assignments)
    except Exception:
        debug_logger.exception("Не удалось дополнить привязки участников служения")


async def _load_upcoming_service_events(
    credentials,
    shm_dir: Path,
    tz,
    debug_logger,
    weeks: int = 6,
    services=None,
    until: date | None = None,
    since: date | None = None,
    backup_manager: BackupManager | None = None,
    force: bool = False,
    registry: ServiceRegistry | None = None,
    source_out: dict[str, str] | None = None,
    *, excel_candidate: bool = False, required_month: date | None = None,
) -> list:
    """Read schedule events from today (or since, if it is earlier) through
    the given number of weeks (or through until, if it is later)."""
    today = datetime.now(tz).date()
    first_day = min(since or today, today)
    last_day = max(today + timedelta(days=weeks * 7), until or today)
    months = []
    month = first_day.replace(day=1)
    while month <= last_day:
        months.append(month)
        month = (month + timedelta(days=32)).replace(day=1)
    if required_month is not None and required_month not in months:
        raise ValueError("Выбранный месяц вне периода загрузки.")
    debug_dir = shm_dir / "debug"
    directory_fd = open_private_directory(debug_dir, create=True)
    os.close(directory_fd)
    file_fd, file_name = tempfile.mkstemp(
        prefix=f"schedule-upcoming-{today:%Y%m%d}-",
        suffix=".xlsx",
        dir=debug_dir,
    )
    os.fchmod(file_fd, 0o600)
    os.close(file_fd)
    xlsx_path = Path(file_name)
    try:
        await _download_schedule(
            credentials.yandex_public_url,
            xlsx_path,
            debug_logger,
            attempts=1,
            interval=0,
            backup_manager=backup_manager,
            cache_dir=shm_dir / "schedule-source",
            force=force,
        )
        if registry is not None and not excel_candidate:
            await _refresh_schedule_reference_data(
                registry, credentials.yandex_public_url, xlsx_path, debug_logger,
                shm_dir / "schedule-source",
            )
        events = []
        for month in months:
            try:
                events_by_service = parse_service_events(
                    xlsx_path, month, debug_logger, services,
                    **({"include_unknown_tasks": True} if excel_candidate else {}),
                    **({"import_month": required_month} if required_month else {}),
                )
            except (SheetNotFoundError, SheetEmptyError):
                # При ручном импорте обязательным является именно выбранный лист.
                if month == (required_month or months[0]):
                    raise
                debug_logger.info(
                    "Лист графика на %s пока недоступен", f"{month:%m.%Y}"
                )
                continue
            except RuntimeError:
                debug_logger.exception(
                    "Лист графика на %s повреждён", f"{month:%m.%Y}"
                )
                raise
            events.extend(
                event
                for service_events in events_by_service.values()
                for event in service_events
                if first_day <= event.event_date <= last_day
            )
        if source_out is not None:
            source_out["digest"] = hashlib.sha256(xlsx_path.read_bytes()).hexdigest()
        return sorted(events, key=lambda event: (event.event_date, event.service_id))
    finally:
        xlsx_path.unlink(missing_ok=True)


def _bot_plan_events(
    registry, first: date, last: date, *, service_id: str | None = None,
    source_sundays: set[str] | None = None, one_off: dict | None = None,
) -> tuple[list, set]:
    """Утверждённые графики бота (решение 15) на месяцы окна: события и
    (служение, месяц) / (служение, дата), которые они заменяют в Excel."""
    if registry is None:
        return [], set()
    months = []
    # Своя дата задачи (среда) — может быть до первого воскресенья месяца,
    # а «вс +1» — уже в следующем: месяцы с запасом в обе стороны.
    month = (first - timedelta(days=7)).replace(day=1)
    while month <= last + timedelta(days=7):
        months.append(f"{month:%Y-%m}")
        month = (month + timedelta(days=32)).replace(day=1)
    events, covered = [], set()
    services = registry.list_services()
    if service_id is not None:
        services = [item for item in services if item["id"] == service_id]
    for service in services:
        people = None
        for key in months:
            plan = registry.get_schedule_plan(service["id"], key)
            if plan is None or plan["approved"] is None:
                continue
            if source_sundays is not None:
                approved = {
                    day: slots for day, slots in plan["approved"].items()
                    if day in source_sundays
                }
                if not approved:
                    continue
                plan = {**plan, "approved": approved}
            # Keep exceptions from the very same snapshot as the event. Reapproval
            # between the read and contact sync must not grant permanent skills.
            if one_off is not None:
                for item in plan.get("approved_one_off", ()):
                    if item["sunday"] in plan["approved"] and first.isoformat() <= item["date"] <= last.isoformat():
                        one_off.setdefault(service["id"], set()).add((item["task"], item["name"]))
            if people is None:
                people = registry.readiness_people(service["id"])
            covered.add((service["id"], key))
            # Свой день задачи (среда спевки) утверждённого воскресенья
            # заменяется и без назначений: убранный из графика человек не
            # возвращается из Excel.
            for day in plan["approved"]:
                for task in plan.get("approved_tasks") or []:
                    if task.get("day") is not None:
                        covered.add((
                            service["id"],
                            date.fromisoformat(day) + timedelta(days=task["day"]),
                        ))
            for event in plan_events(plan, people):
                covered.add((service["id"], event.event_date))
                events.append(event)
    return events, covered


def _has_approved_schedule_for_event(
    registry, service_id: str, event_date: date
) -> bool:
    """Whether an approved DB plan owns this Sunday or shifted task date."""
    _, covered = _bot_plan_events(
        registry, event_date, event_date, service_id=service_id
    )
    return _covered(
        SimpleNamespace(service_id=service_id, event_date=event_date),
        covered,
    )


def _approved_assignments_state(
    registry, service_id: str, event_date: date,
) -> tuple:
    events, covered = _bot_plan_events(
        registry, event_date, event_date, service_id=service_id
    )
    return (
        _covered(
            SimpleNamespace(service_id=service_id, event_date=event_date),
            covered,
        ),
        tuple(event for event in events if event.event_date == event_date),
        registry.one_off_recipients(service_id, event_date),
    )


def _covered(event, covered: set) -> bool:
    """Событие Excel заменено графиком бота: воскресенье утверждённого
    месяца, дата, которая есть в графике бота, или свой день задачи
    утверждённого воскресенья. Среда спевки 28.10
    относится к графику ноября — утверждённый октябрь её не заменяет."""
    return (event.service_id, event.event_date) in covered or (
        event.event_date.weekday() == 6
        and (event.service_id, f"{event.event_date:%Y-%m}") in covered
    )


def _apply_bot_plans(
    events: list, registry, first: date, last: date, *,
    approved_only: bool = False, one_off: dict | None = None,
) -> list:
    """События Excel, где на месяц есть утверждённый график бота, заменяются
    его событиями: дальше график живёт в боте (решение 15)."""
    try:
        planned, covered = _bot_plan_events(registry, first, last, one_off=one_off)
    except Exception:
        if approved_only:
            raise
        # Для не-доставочных экранов сохраняем прежнее поведение при
        # недоступности БД; доставка запрашивает approved_only и fail-closed.
        return events
    if approved_only:
        events = [event for event in events if _covered(event, covered)]
    if not covered:
        return events
    kept, notes = [], {}
    for event in events:
        if not _covered(event, covered):
            kept.append(event)
            continue
        # Пометки Excel («📌 2я часть членское») остаются: график бота
        # заменяет только людей.
        informational = [a for a in event.assignments if a.is_informational]
        if informational:
            notes.setdefault((event.service_id, event.event_date), []).extend(
                informational
            )
    merged = []
    for event in planned:
        if not first <= event.event_date <= last:
            continue
        extra = notes.pop((event.service_id, event.event_date), [])
        merged.append(
            dataclass_replace(
                event, assignments=tuple(event.assignments) + tuple(extra)
            ) if extra else event
        )
    merged += [
        ServiceEvent(service_id, day, tuple(extra))
        for (service_id, day), extra in notes.items()
    ]
    return sorted(
        kept + merged,
        key=lambda event: (event.event_date, event.service_id),
    )


async def _load_month_summary_events(
    loader, registry, cache: dict, now: datetime, *,
    fresh: bool = False, service_ids: set[str] | None = None, **kwargs,
) -> list:
    public_url = kwargs.pop("public_url", None)
    if public_url is not None:
        today = now.date()
        return _approved_service_events(
            registry, public_url, min(kwargs.get("since") or today, today),
            kwargs.get("until") or today + timedelta(weeks=UPCOMING_WEEKS_DEFAULT),
            service_ids=service_ids,
        )
    forced_at = cache.get("forced_at")
    fresh = fresh and (
        forced_at is None or now - forced_at >= timedelta(minutes=10)
    )
    if (
        not fresh
        and cache.get("kwargs") == kwargs
        and now - cache["at"] < timedelta(minutes=30)
    ):
        events = cache["events"]
    else:
        events = await loader(
            force=fresh, with_replacements=False, approved_only=True, **kwargs
        )
        if fresh:
            cache["forced_at"] = now
        cache.update(kwargs=kwargs, at=now, events=events)
    today = now.date()
    start = min(kwargs.get("since") or today, today)
    limit = kwargs.get("until") or today + timedelta(
        weeks=UPCOMING_WEEKS_DEFAULT
    )
    # Кэш не фиксирует утверждение: отмена или замена плана действует
    # немедленно, даже пока другой пользователь ждёт свой график.
    current = _apply_bot_plans(
        events, registry, start, limit, approved_only=True
    )
    if service_ids is not None:
        current = [event for event in current if event.service_id in service_ids]
    return _apply_event_replacements(current, registry)


def _apply_event_replacements(events: list, registry) -> list:
    """События графика с заменами на их даты (этап 3.3): заменённый
    уходит из задачи, заменяющий появляется."""
    if registry is None:
        return events
    result = list(events)
    groups = {}
    for index, event in enumerate(events):
        groups.setdefault((event.service_id, event.event_date), []).append(index)
    for (service_id, event_date), indices in groups.items():
        replacements = registry.list_replacements(service_id, event_date.isoformat())
        if not replacements:
            continue
        assignments = {index: list(result[index].assignments) for index in indices}
        for item in replacements:
            matches = [
                (index, position) for index in indices
                for position, row in enumerate(assignments[index])
                if row.task == item["task"] and not row.is_informational
                and row.name == item["old_name"]
            ]
            if len(matches) > 1:
                raise ReplacementResolutionError(
                    "Не удалось определить назначение для замены: "
                    "на одну дату приходятся несколько одинаковых назначений."
                )
            if matches:
                index, position = matches[0]
                assignments[index][position] = dataclass_replace(
                    assignments[index][position], name=item["new_name"],
                )
                continue
            candidates = [
                (index, row) for index in indices for row in assignments[index]
                if row.task == item["task"] and not row.is_informational
            ]
            if not candidates or any(row.name == item["new_name"] for _, row in candidates):
                continue
            candidate_indices = {index for index, _ in candidates}
            if len(candidate_indices) != 1:
                raise ReplacementResolutionError(
                    "Не удалось определить неделю замены. Проверьте назначения "
                    "в пересекающихся графиках."
                )
            index, row = candidates[0]
            assignments[index].append(dataclass_replace(row, name=item["new_name"]))
        for index in indices:
            unique = tuple(dict.fromkeys(assignments[index]))
            result[index] = dataclass_replace(result[index], assignments=unique)
    return result


def _range_reminder_week(registry, service_id: str, reminder: dict,
                         anchor: date) -> tuple | None:
    """Найти неделю диапазона по дате, от которой считается напоминание."""
    first = anchor - timedelta(days=6)
    sunday = first + timedelta(days=(6 - first.weekday()) % 7)
    matches = []
    while sunday <= anchor + timedelta(days=6):
        if in_reminder_period(sunday, {**reminder, "task_day": None}):
            window = approved_range_window(registry, service_id, sunday)
            if (
                window is not None
                and (not reminder.get("task") or reminder["task"] == window[1])
                and sunday + timedelta(
                    days=(window[0][0] if reminder.get("task")
                          and service_id != "office_cleaning" else 0)
                ) == anchor
            ):
                matches.append(sunday)
        sunday += timedelta(days=7)
    if len(matches) > 1:
        raise ReplacementResolutionError(
            "Начало диапазонов двух недель совпало. Проверьте график."
        )
    if matches:
        sunday = matches[0]
        snapshot = approved_range_week(registry, service_id, sunday)
        if snapshot is not None:
            return sunday, snapshot
    return None


def _ordinary_reminder_sources(
    registry, service_id: str, reminder: dict, event_date: date,
) -> tuple[set[str], set[str] | None]:
    """Ordinary report weeks and the source filter for the reminder."""
    all_sources = set(_source_sundays_for_event(registry, service_id, event_date))
    ordinary_sources = {
        source for source in all_sources
        if approved_range_window(registry, service_id, date.fromisoformat(source)) is None
    }
    source_period = {**reminder, "task_day": None}
    eligible_sources = {
        source for source in ordinary_sources
        if in_reminder_period(date.fromisoformat(source), source_period)
    }
    return ordinary_sources, eligible_sources if eligible_sources != all_sources else None


def _ordinary_task_sources(
    registry, service_id: str, reminder: dict, event_date: date,
) -> tuple[list[str], set[str]]:
    sources = _source_sundays_for_event(registry, service_id, event_date, reminder["task"])
    period = {**reminder, "task_day": None}
    eligible = {
        source for source in sources
        if in_reminder_period(date.fromisoformat(source), period)
        and approved_range_window(registry, service_id, date.fromisoformat(source)) is None
    }
    return sources, eligible


def _range_informational_notes(registry, public_url, service_id, anchor):
    if anchor.weekday() == 6:
        window = approved_range_window(registry, service_id, anchor)
        if window is not None:
            anchor += timedelta(days=window[0][0])
    events = _saved_note_events(registry, public_url, anchor, anchor)
    return format_informational_notes(
        _service_event_assignments([event for event in events if event.service_id == service_id]),
        service_id,
    )


def _range_group_assignments(snapshot: tuple) -> dict:
    merged: dict[str, dict] = {}
    for tasks in snapshot[2].values():
        for task, names in tasks.items():
            item = merged.setdefault(task, {"names": [], "is_informational": False})
            for name in names:
                if name not in item["names"]:
                    item["names"].append(name)
    return merged


def _range_task_responsibles(registry, service_id, snapshot, task, contacts, template):
    """Keep distinct accounts even when two dates in the range have the same name."""
    if not snapshot or not task or "{task_responsibles" not in template:
        return None
    participants = {}
    for day, tasks in snapshot[2].items():
        if not tasks.get(task):
            continue
        overrides = registry.one_off_contacts(service_id, day)
        for name in tasks[task]:
            key = task, name
            contact = overrides.get(key, contacts.get(key)) or {}
            participants.setdefault((name, contact.get("telegram_id")), (name, contact))
    return list(participants.values())


def _range_group_assignment_text(
    registry, service_id: str, sunday: date, snapshot: tuple,
    contacts_by_name: dict, display_names: dict[str, str] | None = None,
    *, covered=frozenset(), legacy_layout=False,
) -> str:
    task = snapshot[1]
    roles = range_assignment_roles(registry, service_id, sunday, snapshot)
    start = sunday + timedelta(days=snapshot[0][0])
    end = sunday + timedelta(days=snapshot[0][1])
    range_label = (
        f"{start:%d.%m} ({WEEKDAYS[start.weekday()]}) – "
        f"{end:%d.%m} ({WEEKDAYS[end.weekday()]})"
    )
    groups = {}
    lines = []
    seen = set(covered)
    for event_date, tasks in sorted(snapshot[2].items()):
        names = tasks.get(task, ())
        if not names:
            continue
        day_contacts = {**contacts_by_name, **registry.one_off_contacts(service_id, event_date)}
        for name in names:
            for day_kind in roles[event_date, name]:
                is_period = not day_kind and start != end
                first, last = (start, end) if is_period else (event_date, event_date)
                entry = (service_id, task, name, first, last)
                if entry in seen:
                    continue
                seen.add(entry)
                day_label = (
                    range_label if is_period else
                    f"{event_date:%d.%m} ({WEEKDAYS[event_date.weekday()]})"
                )
                label = person_label(
                    task, name, day_contacts,
                    display_names=display_names,
                )
                lines.append(f"• {label} — {day_label}")
                groups.setdefault((first, last, day_label), []).append(label)
    if not lines:
        return "" if covered else "⚪ Ответственные не указаны"
    from .services import normalized_name
    if legacy_layout:
        return "\n".join(lines)
    return "\n\n".join(
        format_assignment_group(
            task, labels, date_label=f" — {day_label}",
            show_label=normalized_name(task) in group_task_labels(registry, service_id),
        )
        for (_, _, day_label), labels in groups.items()
    )


def _range_report_assignments(registry, service_id: str, sunday: date) -> dict:
    plan = registry.get_schedule_plan(service_id, sunday.strftime("%Y-%m"))
    if plan is None or plan.get("approved") is None:
        raise ValueError("Утверждённый график изменился.")
    people = registry.readiness_people(service_id)
    assignments = _effective_plan_assignments(
        registry, plan, people, source_sunday=sunday.isoformat(),
    )
    return {
        event_day.isoformat(): {
            task: {"names": names, "is_informational": False}
            for task, names in tasks.items() if names
        }
        for event_day, tasks in assignments.items() if tasks
    }


def _group_preview_state(registry, public_url: str, service_id: str,
                         event_date: date,
                         source_sunday: date | None = None) -> list | tuple:
    if source_sunday is not None:
        state = approved_range_week(registry, service_id, source_sunday)
    else:
        state = _approved_service_events(
            registry, public_url, event_date, event_date, service_ids={service_id},
        )
    days = state[2] if source_sunday is not None and state else (event_date,)
    return (state, tuple(sorted(group_task_labels(registry, service_id))),
            {day: registry.one_off_contacts(service_id, day) for day in days})


def _withdrawn_reminder(event_date: date, date_text: str) -> dict:
    return {
        "has_data": False,
        "event_date": event_date.isoformat(),
        "assignment_removed": True,
        "text": (
            f"График на {date_text} изменился. "
            "Назначение из этого напоминания больше не действует."
        ),
    }


async def get_group_reminder_preview(
    reminder_id: int,
    credentials,
    shm_dir: Path,
    tz,
    registry: ServiceRegistry,
    debug_logger,
    *,
    body: str | None = None,
    manual: bool = False,
    saved_occurrence: tuple[date, date, date | None] | None = None,
    saved_weeks: tuple[list[str], int] | None = None,
    backup_manager: BackupManager | None = None,
) -> dict:
    """Готовит предпросмотр; body подменяет текст напоминания (объединение)."""
    reminder = registry.get_group_reminder(reminder_id)
    if reminder is None:
        raise ValueError("Групповое напоминание больше не существует.")
    service = registry.get_service(reminder["service_id"])
    if service is None:
        raise ValueError("Служение для напоминания не найдено.")

    occurrence = saved_occurrence or group_reminder_occurrence(
        datetime.now(tz), reminder, registry, service["id"],
    )
    if occurrence is None:
        raise ValueError("Период напоминания завершён.")
    event_date, send_date, source_sunday = occurrence
    anchor = event_date
    source_day = (
        source_sunday if isinstance(source_sunday, date)
        else date.fromisoformat(source_sunday)
        if source_sunday is not None else None
    )
    range_snapshot = (
        approved_range_week(
            registry, service["id"], source_day,
        )
        if source_day is not None else None
    )
    if source_day is not None and range_snapshot is None:
        if saved_occurrence is None or event_date != source_day or source_day.weekday() != 6:
            raise ValueError("Утверждённый диапазон изменился. Откройте предпросмотр заново.")
        # A saved range can become an ordinary Sunday. The ordinary loader
        # distinguishes an approved empty date from a missing approval.
        source_day = None
    display_date = event_date.strftime("%d.%m.%Y")
    period_label = None
    if range_snapshot is not None:
        sunday = source_day
        start = sunday + timedelta(days=range_snapshot[0][0])
        end = sunday + timedelta(days=range_snapshot[0][1])
        period_label = (
            f"{start:%d.%m} ({WEEKDAYS[start.weekday()]}) – "
            f"{end:%d.%m} ({WEEKDAYS[end.weekday()]})"
        )
        display_date = period_label
        event_date = sunday
        date_text = f"{start:%d.%m.%Y} – {end:%d.%m.%Y}"
    else:
        date_text = event_date.strftime("%d.%m.%Y")
    result = {
        "date": display_date,
        "send_date": send_date.strftime("%d.%m.%Y"),
        "time": reminder["reminder_time"],
        "text": "",
        "has_data": False,
        "error": None,
    }
    task_sources = set()
    assignment_source_sunday = source_day.isoformat() if source_day else None
    try:
        if range_snapshot is not None:
            assignments = _range_group_assignments(range_snapshot)
            event_found = any(
                task_assignment_names(info)
                for info in assignments.values()
                if not task_is_informational(info)
            )
        else:
            selected_sources = None
            if reminder.get("task"):
                _, task_sources = _ordinary_task_sources(
                    registry, service["id"], reminder, event_date,
                )
                if len(task_sources) == 1:
                    assignment_source_sunday = next(iter(task_sources))
                _, selected_sources = _ordinary_reminder_sources(
                    registry, service["id"], reminder, event_date,
                )
            assignments, event_found = await _load_service_task_assignments(
                credentials,
                shm_dir,
                tz,
                service["id"],
                debug_logger,
                only_date=event_date,
                return_event_found=True,
                services=registry.service_catalog(),
                registry=registry,
                backup_manager=backup_manager,
                require_approved_plan=True,
                include_empty_approved_date=saved_occurrence is not None,
                **({"source_sundays": selected_sources} if selected_sources is not None else {}),
            )
            # A one-off weekday can vanish, or remain covered by another
            # month's task. Only the original Sunday's plan confirms removal.
            if (
                saved_occurrence is not None and reminder.get("task")
                and event_date.weekday() != 6 and _reminder_task_names(reminder, assignments) == []
            ):
                event_found = not task_sources and registry.replacement_date_reapproved(
                    reminder, event_date, saved_weeks,
                )
    except ReplacementResolutionError as exc:
        debug_logger.warning("Не удалось определить неделю замены для предпросмотра")
        result["error"] = str(exc)
        return result
    except Exception:
        debug_logger.exception(
            "Не удалось загрузить график для предпросмотра напоминания %s",
            reminder_id,
        )
        result["error"] = "Не удалось загрузить график. Попробуйте позже."
        return result

    if saved_occurrence is not None and (event_found or range_snapshot is not None):
        names = _reminder_task_names(reminder, assignments)
        if names == [] or not any(
            not task_is_informational(info) and task_assignment_names(info)
            for info in assignments.values()
        ):
            return _withdrawn_reminder(event_date, date_text)

    if not event_found:
        result["error"] = f"Нет данных из графика на {date_text}."
        return result

    if not any(
        not task_is_informational(task_info)
        and (range_snapshot is None or task_assignment_names(task_info))
        for task_info in assignments.values()
    ):
        result["error"] = (
            "На эту дату нет задач с ответственными. "
            "Уведомление не будет отправлено."
        )
        return result

    if _reminder_task_names(reminder, assignments) == []:
        result["error"] = (
            f"На {date_text} для задачи «{reminder['task']}» никто не "
            "назначен. Напоминание не будет отправлено."
        )
        return result

    contacts = registry.list_responsible_contacts(
        credentials.admin_tg_id, service["id"]
    )
    contacts_by_name = unambiguous_contacts(contacts)
    if range_snapshot is None:
        contacts_by_name.update(registry.one_off_contacts(service["id"], event_date))
    result["event_date"] = event_date.isoformat()
    result["source_sunday"] = source_day.isoformat() if source_day else None
    result["assignment_source_sunday"] = assignment_source_sunday
    result["assignment_weeks"] = sorted(task_sources)
    result["period"] = period_label
    source_context = {"source_sunday": assignment_source_sunday} if assignment_source_sunday else {}
    try:
        result["schedule_state"] = _group_preview_state(
            registry, credentials.yandex_public_url, service["id"], event_date,
            source_day,
        )
    except ReplacementResolutionError as exc:
        debug_logger.warning("Не удалось определить неделю замены для предпросмотра")
        result["error"] = str(exc)
        return result
    template = (
        body if body is not None
        else registry.resolve_group_text(reminder, service)
    )
    if range_snapshot is not None and template == DEFAULT_GROUP_TEMPLATE:
        template = (
            "Напоминание о служении «{service_name}»:\n{task_assignments}"
        )
    try:
        field_values = resolve_assignment_fields(
            registry, service["id"], event_date, template,
            datetime.now(tz).date() if manual else send_date,
            reminder.get("task"),
            **source_context,
        )
        result["assignment_state"] = field_values.state
        result["warnings"] = field_values.warnings
        result["text"] = _render_group_reminder(
            template, reminder, service, assignments, contacts_by_name,
            date_text, registry.service_display_names(service["id"]),
            assignment_fields=field_values,
            visible_task_labels=group_task_labels(registry, service["id"]),
            informational_notes=(
                _range_informational_notes(
                    registry, credentials.yandex_public_url, service["id"], anchor,
                )
                if range_snapshot is not None and "{informational_notes" in template
                else None
            ),
            task_assignments_text=(
                _range_group_assignment_text(
                    registry, service["id"], source_day, range_snapshot,
                    contacts_by_name, registry.service_display_names(service["id"]),
                )
                if range_snapshot is not None else None
            ),
            range_responsibles=_range_task_responsibles(
                registry, service["id"], range_snapshot, reminder.get("task"), contacts_by_name, template,
            ),
            event_notes=resolve_event_note(
                registry, service["id"], event_date, reminder.get("task"),
                template=template,
                include_scheduled=False,
                public_url=credentials.yandex_public_url if "{event_notes" in template else None,
                **source_context,
            ),
        )
    except (AssignmentFieldResolutionError, ReplacementResolutionError) as exc:
        debug_logger.exception("Не удалось разрешить поля назначений")
        result["error"] = str(exc)
        return result
    except (sqlite3.Error, EventNoteResolutionError) as exc:
        debug_logger.exception("Не удалось прочитать заметки для предпросмотра")
        result["error"] = (
            f"Не удалось прочитать заметки события: {exc}"
            if isinstance(exc, EventNoteResolutionError)
            else "Не удалось прочитать заметки события или назначения. Попробуйте позже."
        )
        return result
    except (AttributeError, IndexError, ValueError):
        debug_logger.exception("Не удалось подготовить поля группового шаблона")
        result["error"] = "Ошибка в синтаксисе шаблона."
        return result
    if not plain_text(result["text"]).strip():
        result["empty_text"] = True
        result["error"] = "После подстановки полей текст пуст. Проверьте текст напоминания."
        return result
    result["has_data"] = True
    return result


async def get_template_preview(
    service_id: str,
    kind: str,
    template: str | None,
    credentials,
    shm_dir: Path,
    tz,
    registry: ServiceRegistry,
    debug_logger,
    backup_manager: BackupManager | None = None,
) -> dict:
    """Предпросмотр шаблона служения на ближайшее воскресенье.

    kind: "default" — шаблон группового напоминания по умолчанию,
    "report" — отчёт админам. template — черновик из настройки;
    None — встроенный шаблон.
    """
    service = registry.get_service(service_id)
    if service is None:
        raise ValueError("Служение не найдено.")
    event_date = _next_sunday_in_tz(tz)
    date_text = event_date.strftime("%d.%m.%Y")
    result = {"date": date_text, "text": "", "has_data": False, "error": None}
    raw: dict = {}
    try:
        assignments, event_found = await _load_service_task_assignments(
            credentials,
            shm_dir,
            tz,
            service_id,
            debug_logger,
            only_date=event_date,
            return_event_found=True,
            services=registry.service_catalog(),
            registry=registry,
            raw_out=raw,
            backup_manager=backup_manager,
        )
    except ReplacementResolutionError as exc:
        debug_logger.warning("Не удалось определить неделю замены для предпросмотра")
        result["error"] = str(exc)
        return result
    except Exception:
        debug_logger.exception(
            "Не удалось загрузить график для предпросмотра шаблона %s",
            service_id,
        )
        result["error"] = "Не удалось загрузить график. Попробуйте позже."
        return result
    if not event_found:
        result["error"] = f"Нет данных из графика на {date_text}."
        return result
    try:
        if kind == "report":
            # Как при отправке: замены применяет сам отчёт.
            result["text"] = report_text(
                registry, service, event_date, raw,
                credentials.admin_tg_id, TELEGRAM_TEXT_LIMIT, template,
            )
        else:
            contacts = registry.list_responsible_contacts(
                credentials.admin_tg_id, service_id
            )
            field_values = resolve_assignment_fields(
                registry, service_id, event_date,
                template or DEFAULT_GROUP_TEMPLATE, datetime.now(tz).date(),
            )
            result["warnings"] = field_values.warnings
            result["text"] = _render_group_reminder(
                template or DEFAULT_GROUP_TEMPLATE,
                {"task": None},
                service,
                assignments,
                unambiguous_contacts(contacts)
                | registry.one_off_contacts(service_id, event_date),
                date_text,
                registry.service_display_names(service_id),
                assignment_fields=field_values,
                visible_task_labels=group_task_labels(registry, service["id"]),
                event_notes=resolve_event_note(
                    registry, service_id, event_date,
                    template=template or DEFAULT_GROUP_TEMPLATE,
                    include_scheduled=False,
                    public_url=(
                        credentials.yandex_public_url if template and "{event_notes" in template
                        else None
                    ),
                ),
            )
    except (AssignmentFieldResolutionError, ReplacementResolutionError) as exc:
        debug_logger.exception("Не удалось разрешить поля назначений шаблона")
        result["error"] = str(exc)
        return result
    except (sqlite3.Error, EventNoteResolutionError) as exc:
        debug_logger.exception("Не удалось прочитать заметки для предпросмотра шаблона")
        result["error"] = (
            f"Не удалось прочитать заметки события: {exc}"
            if isinstance(exc, EventNoteResolutionError)
            else "Не удалось прочитать заметки события или назначения. Попробуйте позже."
        )
        return result
    except (AttributeError, IndexError, ValueError):
        debug_logger.exception("Не удалось подготовить поля шаблона служения")
        result["error"] = "Ошибка в синтаксисе шаблона."
        return result
    result["has_data"] = True
    return result


class _TemplateValues(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _reminder_task_names(reminder: dict, assignments: dict) -> list[str] | None:
    """Ответственные задачи напоминания на дату; None — напоминание общее."""
    task = reminder.get("task")
    if not task:
        return None
    task_info = assignments.get(task)
    if task_info is None or task_is_informational(task_info):
        return []
    return task_assignment_names(task_info)


def _render_group_reminder(
    template: str,
    reminder: dict,
    service: dict,
    assignments: dict,
    contacts_by_name: dict,
    date_text: str,
    display_names: dict[str, str] | None = None,
    *,
    event_notes: str = "",
    assignment_fields: AssignmentFields | None = None,
    task_assignments_text: str | None = None,
    range_responsibles: list[tuple[str, dict]] | None = None,
    informational_notes: str | None = None,
    visible_task_labels: set[str] | None = None,
) -> str:
    """Текст группового напоминания; для задачи — только её ответственные."""
    task = reminder.get("task") or ""
    task_names = _reminder_task_names(reminder, assignments)
    scoped = (
        {task: assignments[task]} if task_names else assignments
    )
    return template.format_map(
        _TemplateValues(
            service_name=service["name"],
            sunday_date=date_text,
            task_assignments=(
                task_assignments_text
                if task_assignments_text is not None
                else format_task_assignments(
                    scoped, contacts_by_name,
                    display_names=display_names,
                    service_id=service["id"], visible_task_labels=visible_task_labels,
                )
            ),
            informational_notes=(
                format_informational_notes(assignments, service["id"])
                if informational_notes is None else informational_notes
            ),
            event_notes=event_notes,
            week_task_assignments=assignment_fields.week if assignment_fields else "",
            service_assignments=assignment_fields.services if assignment_fields else {},
            task=task,
            task_responsibles=(
                ", ".join(
                    person_label(task, name, {(task, name): contact}, display_names=display_names)
                    for name, contact in range_responsibles
                ) if range_responsibles is not None else format_task_responsibles(
                    task, task_names, contacts_by_name, display_names=display_names,
                ) if task_names else ""
            ),
        )
    )


def _same_reminder_slot(registry: ServiceRegistry, reminder: dict) -> bool:
    """Срок и время напоминания не менялись с начала обработки."""
    current = registry.get_group_reminder(reminder["id"])
    return current is not None and (
        current["reminder_days"], current["reminder_time"]
    ) == (reminder["reminder_days"], reminder["reminder_time"])


async def _notify_unapproved_schedule(
    bot, credentials, registry: ServiceRegistry, service_id: str,
    event_date: date, debug_logger,
) -> None:
    month = f"{event_date:%Y-%m}"
    if not registry.claim_readiness_notice(
        service_id, month, "schedule-unapproved"
    ):
        return
    service = registry.get_service(service_id)
    service_name = service["name"] if service else service_id
    delivered = await _notify_admin(
        bot,
        credentials.admin_tg_id,
        f"Напоминания для служения «{service_name}» на "
        f"{event_date:%m.%Y} не отправляются: администратор ещё не "
        "утвердил график и не сохранил его в БД бота. Откройте "
        "«📊 График Excel» или «📅 График», проверьте назначения и "
        "утвердите график.",
        debug_logger,
    )
    if not delivered:
        registry.release_readiness_notice(
            service_id, month, "schedule-unapproved"
        )


def _capture_and_schedule_group_reminder_messages(
    registry: ServiceRegistry,
    service_id: str,
    reminder_id: int,
    event_date: str,
    message_refs: tuple[tuple[int, int], ...],
    ttl_hours: int,
    debug_logger,
) -> None:
    sent_at = datetime.now(timezone.utc)
    try:
        registry.capture_group_reminder_messages(
            service_id,
            reminder_id,
            event_date,
            message_refs,
            ttl_hours,
            sent_at=sent_at,
        )
    except Exception:
        debug_logger.exception(
            "Не удалось сохранить снимок сообщений напоминания %s "
            "для автоудаления",
            reminder_id,
        )
    registry.record_group_reminder_messages(
        service_id,
        reminder_id,
        event_date,
        message_refs,
        ttl_hours,
        sent_at=sent_at,
    )


def _group_reminder_period_end_offsets(
    registry: ServiceRegistry, debug_logger: logging.Logger,
) -> dict[int, int | None]:
    """Смещения конца периода. None оставляет напоминание до следующей проверки."""
    offsets: dict[int, int | None] = {}
    for service in registry.list_services():
        for reminder in registry.list_group_reminders(service["id"]):
            if not (reminder["enabled"] and reminder.get("active_until")):
                continue
            try:
                offsets[reminder["id"]] = group_reminder_period_offsets(
                    registry, reminder,
                )[1]
            except Exception:
                offsets[reminder["id"]] = None
                debug_logger.exception(
                    "Не удалось вычислить срок периода напоминания %s "
                    "служения %s. Повторим проверку позже.",
                    reminder["id"], service["id"],
                )
    return offsets


async def _process_service_reminder(
    bot: Bot,
    credentials,
    shm_dir: Path,
    tz,
    registry: ServiceRegistry,
    service_id: str,
    reminder_id: int,
    interaction_logger,
    debug_logger,
    *,
    run_date: date | None = None,
    state_cache: StateCache | None = None,
    backup_manager: BackupManager | None = None,
    _ordinary_only: bool = False,
    _max_retry: dict | None = None,
) -> None:
    service = registry.get_service(service_id)
    if service is None or not service["enabled"]:
        return
    reminder = registry.get_group_reminder(reminder_id)
    if (
        reminder is None
        or reminder["service_id"] != service_id
        or not reminder["enabled"]
    ):
        return

    async def notify_admin(message: str) -> bool:
        if _max_retry is not None:
            return False
        return await _notify_admin(bot, credentials.admin_tg_id, message, debug_logger)

    run_date = run_date or datetime.now(tz).date()
    max_chat_id = service.get("max_chat_id")
    if _max_retry is not None and (
        max_chat_id != _max_retry["chat_id"]
        or not registry.max_group_reminder_pending(reminder_id, _max_retry["event_date"], max_chat_id)
    ):
        return
    def discard_retry() -> None:
        if _max_retry is not None:
            registry.discard_max_group_reminder(reminder_id, _max_retry["event_date"], max_chat_id)

    if _max_retry is not None:
        stored_date = date.fromisoformat(_max_retry["event_date"])
        # Утверждённое окно могло измениться, пока бот был выключен.
        retry_deadline = stored_date + timedelta(days=0 if _ordinary_only else 6)
        if retry_deadline < datetime.now(tz).date():
            discard_retry()
            return

    event_date = run_date + timedelta(days=reminder["reminder_days"])
    anchor = event_date
    selected_sources = None
    report_source = None
    shared_ordinary_report = False
    ordinary_sources: set[str] = set()
    try:
        range_week = (
            None if _ordinary_only else
            _range_reminder_week(registry, service_id, reminder, event_date)
        )
        if range_week is None and event_date.weekday() == 6 and not reminder.get("task"):
            snapshot = approved_range_window(registry, service_id, event_date)
            if (
                snapshot is not None and snapshot[0][0] != 0
            ):
                discard_retry()
                return
        if reminder.get("task"):
            sources, ordinary_sources = _ordinary_task_sources(
                registry, service_id, reminder, event_date,
            )
            if range_week and ordinary_sources and _max_retry is None:
                await _process_service_reminder(
                    bot, credentials, shm_dir, tz, registry, service_id,
                    reminder_id, interaction_logger, debug_logger,
                    run_date=anchor - timedelta(days=reminder["reminder_days"]),
                    state_cache=state_cache, backup_manager=backup_manager,
                    _ordinary_only=True,
                )
            if range_week is None and sources and not ordinary_sources:
                discard_retry()
                return
            if ordinary_sources and range_week is None:
                date_report_sources, selected_sources = _ordinary_reminder_sources(
                    registry, service_id, reminder, event_date,
                )
                shared_ordinary_report = len(date_report_sources) > 1
                if selected_sources is not None and len(date_report_sources) == 1:
                    report_source = next(iter(date_report_sources))
    except (ValueError, sqlite3.Error, ReplacementResolutionError, EventNoteResolutionError) as exc:
        debug_logger.exception("Не удалось определить неделю диапазона для напоминания")
        await notify_admin(f"Напоминание «{service['name']}» не отправлено: {exc}")
        return
    range_snapshot = range_week[1] if range_week is not None else None
    if range_week is not None:
        event_date = range_week[0]
    last_max_day = event_date
    if range_snapshot is not None:
        # Retries retain the original scheduled run_date, not today's date.
        last_max_day = max(
            run_date,
            event_date + timedelta(days=range_snapshot[0][1]),
            max(range_snapshot[2], default=event_date),
        )
    if _max_retry is not None and (
        event_date.isoformat() != _max_retry["event_date"]
        or last_max_day < datetime.now(tz).date()
    ):
        discard_retry()
        return
    source_sunday = (
        event_date.isoformat() if range_week else
        next(iter(ordinary_sources)) if len(ordinary_sources) == 1 else None
    )
    source_context = {"source_sunday": source_sunday} if source_sunday else {}
    # Задание срабатывает каждый день; событие — в день, от которого
    # считается напоминание (решение 17, 5а): общее — воскресенье, задачи —
    # её день. Задача в другой день (разовый день человека: спевка в
    # воскресенье) — тоже, если в графике она на эту дату есть.
    on_day = range_week is not None or is_reminder_event_date(event_date, reminder)
    if not on_day and not reminder.get("task"):
        discard_retry()
        return
    # Период — по воскресенью недели. Разовый день: понедельник — после
    # своего воскресенья (окно «вс +1»), вт–сб — до него (спевка «вс −4»).
    week_sunday = (
        event_date - timedelta(days=1) if event_date.weekday() == 0
        else event_date + timedelta(days=(6 - event_date.weekday()) % 7)
    )
    if not ordinary_sources and not (
        in_reminder_period(
            event_date, {**reminder, "task_day": None} if range_week else reminder
        ) if on_day
        else in_reminder_period(week_sunday, {**reminder, "task_day": None})
    ):
        interaction_logger.info(
            "Уведомление %s служения %s пропущено: %s вне периода",
            reminder_id, service_id, event_date,
        )
        discard_retry()
        return
    try:
        approved_plan = _has_approved_schedule_for_event(
            registry, service_id, event_date
        )
        approved_state = (
            approved_range_week(registry, service_id, event_date)
            if range_week else _approved_assignments_state(registry, service_id, event_date)
        )
    except Exception:
        debug_logger.exception(
            "Не удалось проверить утверждённый график служения %s",
            service_id,
        )
        await notify_admin(
            f"Напоминание для служения «{service['name']}» на "
            f"{event_date:%d.%m.%Y} не отправлено: не удалось проверить, "
            "утверждён ли график в БД бота.",
        )
        return
    if not approved_plan:
        interaction_logger.warning(
            "Напоминание служения %s пропущено: график на %s не утверждён",
            service_id, event_date.strftime("%Y-%m"),
        )
        if _max_retry is None:
            await _notify_unapproved_schedule(
                bot, credentials, registry, service_id, event_date, debug_logger
            )
        return
    if range_week is not None and approved_state != range_snapshot:
        debug_logger.info("Диапазон графика изменился во время подготовки напоминания")
        return

    def current_replacements():
        replacement_sunday = (
            next(iter(selected_sources))
            if selected_sources is not None and len(selected_sources) == 1 else None
        )
        return registry.list_replacements(
            service_id, event_date.isoformat(), source_sunday=replacement_sunday,
        )

    max_replacements = None
    max_preparation_failed = False
    if max_chat_id is not None and not range_week:
        try:
            max_replacements = current_replacements()
        except Exception:
            debug_logger.exception("Не удалось проверить замены для напоминания MAX")
            max_preparation_failed = True
    saved_notes = []
    schedule_issues: list[str] = []
    report_assignments: dict = {}
    report_approval = None
    if not range_week and _max_retry is None and service.get("group_chat_id") is not None:
        try:
            report_approval = ordinary_report_approval(registry, service_id, event_date)
        except Exception:
            # A report-only lookup must not block either group delivery.
            debug_logger.exception("Не удалось проверить источник отчёта служения %s", service_id)
    try:
        if range_week:
            assignments = _range_group_assignments(range_snapshot)
            event_found = bool(assignments)
        else:
            assignments, event_found = await _load_service_task_assignments(
                credentials,
                shm_dir,
                tz,
                service_id,
                debug_logger,
                only_date=event_date,
                return_event_found=True,
                services=registry.service_catalog(),
                issues=schedule_issues,
                registry=registry,
                saved_notes_out=saved_notes,
                raw_out=report_assignments,
                backup_manager=backup_manager,
                require_approved_plan=True,
                **({"source_sundays": selected_sources} if selected_sources is not None else {}),
            )
    except Exception as exc:
        debug_logger.exception(
            "Не удалось подготовить уведомление служения %s на %s",
            service_id,
            event_date,
        )
        if not on_day:
            # Проверка разового дня идёт ежедневно — сбой только в лог,
            # админ узнает о нём в день задачи.
            return
        await notify_admin(
            f"Не удалось подготовить уведомление «{service['name']}» "
            f"на {event_date:%d.%m.%Y}: {type(exc).__name__}: {exc}",
        )
        return
    no_task_assignments = _reminder_task_names(reminder, assignments) == []
    no_assignments = not any(
        not task_is_informational(info) and (not range_week or task_assignment_names(info))
        for info in assignments.values()
    )
    cancel_pending = (
        (not event_found or no_task_assignments or no_assignments)
        and max_chat_id is not None
        and registry.max_group_reminder_pending(reminder_id, event_date.isoformat(), max_chat_id)
    )
    if not cancel_pending and (not event_found or (not on_day and no_task_assignments)):
        return
    issues_recipient = "admin:schedule-issues"
    today = datetime.now(tz).date()
    for reported, reported_on in list(_REPORTED_SHEET_ISSUES.items()):
        if reported_on != today:
            _REPORTED_SHEET_ISSUES.pop(reported, None)
    schedule_issues = [
        issue for issue in schedule_issues
        if not (
            issue.startswith(SHEET_ISSUE_PREFIX)
            and issue in _REPORTED_SHEET_ISSUES
        )
    ]
    if schedule_issues and not registry.is_group_reminder_delivered(
        reminder["id"], event_date.isoformat(), issues_recipient
    ):
        unique_issues = list(dict.fromkeys(schedule_issues))
        notified = await notify_admin(
            f"Проверьте график «{service['name']}» на "
            f"{event_date:%d.%m.%Y}:\n"
            + "\n".join(f"• {issue}" for issue in unique_issues),
        )
        if notified:
            registry.mark_group_reminder_delivered(
                reminder["id"], event_date.isoformat(), issues_recipient
            )
            for issue in unique_issues:
                if issue.startswith(SHEET_ISSUE_PREFIX):
                    _REPORTED_SHEET_ISSUES[issue] = today

    try:
        contacts = registry.list_responsible_contacts(
            credentials.admin_tg_id, service_id
        )
        temporary_contacts = {} if range_week else registry.one_off_contacts(service_id, event_date)
    except Exception as exc:
        debug_logger.exception(
            "Не удалось загрузить контакты служения %s", service_id
        )
        await notify_admin(
            f"Не удалось загрузить контакты служения «{service['name']}»: "
            f"{type(exc).__name__}: {exc}",
        )
        return
    contacts_by_name = unambiguous_contacts(contacts)
    contacts_by_name.update(temporary_contacts)
    for task, task_info in assignments.items():
        if not task_is_informational(task_info):
            continue
        stale_contacts = [
            contact
            for contact in contacts
            if contact["task"] == task
        ]
        if stale_contacts:
            debug_logger.debug(
                "Информационная задача исключена из привязок служения %s: "
                "%s (в БД сохранено привязок: %s)",
                service_id,
                task,
                len(stale_contacts),
            )
    date_text = event_date.strftime("%d.%m.%Y")
    rule_template = registry.resolve_group_text(reminder, service)
    group_template = rule_template
    if range_week and group_template == DEFAULT_GROUP_TEMPLATE:
        group_template = (
            "Напоминание о служении «{service_name}»:\n{task_assignments}"
        )
    try:
        field_values = AssignmentFields()
        group_text = ""
        rendered_content = not cancel_pending
        if rendered_content:
            field_values = resolve_assignment_fields(
                registry, service_id, event_date, group_template,
                datetime.now(tz).date(), reminder.get("task"),
                **source_context,
            )
            for warning in field_values.warnings:
                debug_logger.warning("Поле группового напоминания: %s", warning)
            display_names = registry.service_display_names(service_id)
            range_text = (
                _range_group_assignment_text(
                    registry, service_id, event_date, range_snapshot, contacts_by_name, display_names,
                ) if range_week else None
            )
            def current_event_note():
                return resolve_event_note(
                    registry, service_id, event_date, reminder.get("task"),
                    template=group_template, include_scheduled=False,
                    public_url=credentials.yandex_public_url if "{event_notes" in group_template else None,
                    **source_context,
                )

            render_options = dict(
                assignment_fields=field_values,
                visible_task_labels=group_task_labels(registry, service["id"]),
                informational_notes=(
                    _range_informational_notes(
                        registry, credentials.yandex_public_url, service_id, anchor,
                    )
                    if range_week and "{informational_notes" in group_template else None
                ),
                task_assignments_text=range_text,
                range_responsibles=_range_task_responsibles(
                    registry, service_id, range_snapshot, reminder.get("task"), contacts_by_name, group_template,
                ),
                event_notes=current_event_note(),
            )
            reminder_date_text = date_text
            if range_week:
                start, end = (event_date + timedelta(days=offset) for offset in range_snapshot[0])
                reminder_date_text = f"{start:%d.%m.%Y} – {end:%d.%m.%Y}"
            group_text = _render_group_reminder(
                group_template, reminder, service, assignments, contacts_by_name,
                reminder_date_text, display_names, **render_options,
            )
    except (AttributeError, IndexError, KeyError, ValueError, sqlite3.Error) as exc:
        debug_logger.exception("Не удалось подготовить групповое напоминание")
        await notify_admin(
            f"Не удалось подготовить текст напоминания служения «{service['name']}»: "
            f"{type(exc).__name__}",
        )
        return

    if no_task_assignments and not cancel_pending:
        # Напоминание задачи без ответственных на дату не отправляется.
        missing_recipient = "admin:no-task-responsibles"
        if not registry.is_group_reminder_delivered(
            reminder["id"], event_date.isoformat(), missing_recipient
        ) and await notify_admin(
            f"⚠️ Напоминание «{service['name']}» для задачи "
            f"«{reminder['task']}» на {date_text} не отправлено: "
            "в графике никто не назначен.",
        ):
            registry.mark_group_reminder_delivered(
                reminder["id"], event_date.isoformat(), missing_recipient
            )
        return

    if no_assignments and not cancel_pending:
        await notify_admin(
            f"В графике найдено служение «{service['name']}» на "
            f"{date_text}, но задачи не назначены.",
        )
        return

    empty_group_text = not cancel_pending and not plain_text(group_text).strip()
    if empty_group_text:
        recipient = "admin:empty-group-text"
        if not registry.is_group_reminder_delivered(reminder_id, event_date.isoformat(), recipient):
            if await notify_admin(
                f"Напоминание «{service['name']}» на {date_text} не отправлено: "
                "после подстановки полей текст пуст. Проверьте текст напоминания.",
            ):
                registry.mark_group_reminder_delivered(reminder_id, event_date.isoformat(), recipient)
        # Empty text can only retract earlier MAX parts. A delivered Telegram
        # reminder may still need its independent ordinary report below.
        cancel_pending = max_chat_id is not None and registry.max_group_reminder_pending(
            reminder_id, event_date.isoformat(), max_chat_id,
        )
        if not cancel_pending and report_approval is None:
            return

    group_chat_id = service["group_chat_id"]
    group_recipient = f"group:{group_chat_id}"
    event_iso = event_date.isoformat()
    max_recipient = f"max:{max_chat_id}"
    if (group_chat_id is not None or max_chat_id is not None) and not _same_reminder_slot(
        registry, reminder,
    ):
        debug_logger.info(
            "Напоминание %s перенесено во время подготовки — отправка отменена",
            reminder_id,
        )
        return
    telegram_due = (
        not empty_group_text and not cancel_pending and _max_retry is None and group_chat_id is not None
        and not registry.is_group_reminder_delivered(reminder["id"], event_iso, group_recipient)
    )
    max_due = (
        max_chat_id is not None and (not empty_group_text or cancel_pending)
        and (reminder_id, event_iso, max_chat_id) not in registry.pending_group_max_receipts
        and not registry.is_group_reminder_delivered(reminder["id"], event_iso, max_recipient)
    )
    telegram_fits = not telegram_due or visible_units(group_text) <= TELEGRAM_TEXT_LIMIT

    def current_group(key: str, chat_id: int) -> bool:
        current_service = registry.get_service(service_id) or {}
        current = registry.get_group_reminder(reminder_id)
        rule_fields = (
            "reminder_days", "reminder_time", "active_from", "active_until", "task", "task_day", "body",
        )
        return bool(
            current_service.get("enabled") and current_service.get(key) == chat_id
            and (key != "group_chat_id" or current_service.get("group_thread_id") == service.get("group_thread_id"))
            and current and current["enabled"]
            and all(current.get(field) == reminder.get(field) for field in rule_fields)
            and registry.resolve_group_text(current, current_service) == rule_template
        )

    def current_max_reminder() -> bool:
        return (
            current_group("max_chat_id", max_chat_id)
            and datetime.now(tz).date() <= last_max_day
            and current_max_render()
        )

    def current_max_names() -> bool:
        if not rendered_content:
            return True
        names = registry.service_display_names(service_id)
        if names == display_names:
            return True
        if layout < 2:
            # Historical layouts may also append names outside the template.
            return False
        # A cleared short name must not fall back to the old contact snapshot.
        names.update({name: name for name in display_names.keys() - names.keys()})
        options = render_options
        if range_week:
            options = {**options, "task_assignments_text": _range_group_assignment_text(
                registry, service_id, event_date, range_snapshot, contacts_by_name, names,
            )}
        return group_text == _render_group_reminder(
            group_template, reminder, service, assignments, contacts_by_name,
            reminder_date_text, names, **options,
        )

    def current_max_render() -> bool:
        # An accepted POST still counts when only eligibility was disabled.
        # Changed visible content must instead stay pending for reconciliation.
        current = registry.get_group_reminder(reminder_id)
        current_service = registry.get_service(service_id)
        return bool(
            current and current_service
            and all(current.get(field) == reminder.get(field) for field in ("task", "task_day"))
            and registry.resolve_group_text(current, current_service) == rule_template
            and all(current_approval())
            and current_max_names()
            and (
                not rendered_content or "{informational_notes" not in group_template
                or _range_informational_notes(
                    registry, credentials.yandex_public_url, service_id, anchor if range_week else event_date,
                ) == (
                    render_options["informational_notes"] if range_week else
                    format_informational_notes(_service_event_assignments(saved_notes), service_id)
                )
            )
        )

    def current_approval() -> tuple[bool, bool]:
        if not _has_approved_schedule_for_event(registry, service_id, event_date):
            return False, False
        same_assignments = approved_state == (
            approved_range_week(registry, service_id, event_date)
            if range_week else _approved_assignments_state(registry, service_id, event_date)
        )
        if same_assignments and rendered_content:
            if reminder.get("task") and not range_week:
                _, current_sources = _ordinary_task_sources(registry, service_id, reminder, event_date)
                if current_sources != ordinary_sources:
                    return True, False
            same_assignments = render_options["visible_task_labels"] == group_task_labels(registry, service_id)
            if same_assignments and "{event_notes" in group_template:
                same_assignments = current_event_note() == render_options["event_notes"]
            if same_assignments and range_week:
                same_assignments = range_text == _range_group_assignment_text(
                    registry, service_id, event_date, range_snapshot, contacts_by_name, display_names,
                )
        if same_assignments and max_replacements is not None:
            same_assignments = max_replacements == current_replacements()
        if same_assignments and field_values.state:
            same_assignments = field_values.state == resolve_assignment_fields(
                registry, service_id, event_date, group_template,
                datetime.now(tz).date(), reminder.get("task"),
                **source_context,
            ).state
        return True, same_assignments

    async def verify_approval() -> bool:
        try:
            still_approved, same_assignments = current_approval()
        except Exception:
            debug_logger.exception(
                "Не удалось повторно проверить утверждённый график "
                "служения %s",
                service_id,
            )
            await notify_admin(
                f"Групповое уведомление «{service['name']}» на "
                f"{date_text} не отправлено: не удалось повторно "
                "проверить утверждённый график в БД бота.",
            )
            return False
        if not still_approved:
            if _max_retry is None:
                await _notify_unapproved_schedule(
                    bot, credentials, registry, service_id, event_date, debug_logger,
                )
            return False
        if not same_assignments:
            debug_logger.info(
                "Утверждённые назначения %s на %s изменились "
                "во время подготовки — отправка отменена",
                service_id, event_date,
            )
        return same_assignments

    planned_at = reminder_journal.planned_time(run_date, reminder["reminder_time"], tz)
    if max_due:
        try:
            registry.defer_max_group_reminder(
                reminder_id, event_iso, max_chat_id, run_date, _ordinary_only, last_max_day,
                planned_at=planned_at,
            )
        except sqlite3.Error:
            debug_logger.exception("Не удалось сохранить задание повтора MAX для напоминания %s", reminder_id)

    if group_chat_id is None and max_chat_id is None:
        await _notify_admin(
            bot,
            credentials.admin_tg_id,
            f"Для служения «{service['name']}» не задан групповой чат.",
            debug_logger,
        )
    elif telegram_due and current_group("group_chat_id", group_chat_id):
        route = reminder_edits.delivery_route(registry, service)
        if not telegram_fits:
            await _notify_admin(
                bot,
                credentials.admin_tg_id,
                f"Групповое уведомление «{service['name']}» на {date_text} "
                "превышает ограничение Telegram и не отправлено.",
                debug_logger,
            )
        elif await verify_approval():
            ttl_hours = reminder.get("ttl_hours")
            if ttl_hours is None:
                ttl_hours = service.get("group_reminder_ttl_hours")
            message_refs: list[tuple[int, int]] = []

            started = datetime.now(timezone.utc)
            try:
                tracked_send = reminder_journal.telegram_sender(
                    registry, bot.send_message, service_id, reminder_id,
                    event_date, "auto", ttl_hours, debug_logger, planned_at=planned_at,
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
                    group_chat_id,
                    group_text,
                    service,
                    registry=registry,
                    logger=debug_logger,
                )
            except Exception as exc:
                if ttl_hours is not None and message_refs:
                    try:
                        _capture_and_schedule_group_reminder_messages(
                            registry,
                            service_id,
                            reminder["id"],
                            event_date.isoformat(),
                            tuple(message_refs),
                            ttl_hours,
                            debug_logger,
                        )
                    except Exception:
                        debug_logger.exception(
                            "Не удалось запланировать удаление частично "
                            "отправленного напоминания %s",
                            reminder["id"],
                        )
                debug_logger.exception(
                    "Не удалось отправить групповое уведомление %s на %s",
                    service_id,
                    event_date,
                )
                await _notify_admin(
                    bot,
                    credentials.admin_tg_id,
                    f"Не удалось отправить групповое уведомление в Telegram "
                    f"«{service['name']}» на {date_text}: "
                    f"{type(exc).__name__}.",
                    debug_logger,
                )
            else:
                sent_at = datetime.now(timezone.utc)
                reminder_edits.remember(
                    registry, route, reminder, message_refs, event_date, event_date if range_week else None,
                    started.astimezone(tz).date(), ttl_hours, started, debug_logger, field_values.state,
                    assignment_weeks=ordinary_sources if not range_week else None,
                    delivered_at=getattr(tracked_send, "accepted_at", None),
                )
                if ttl_hours is not None and message_refs:
                    try:
                        registry.capture_group_reminder_messages(
                            service_id,
                            reminder["id"],
                            event_date.isoformat(),
                            tuple(message_refs),
                            ttl_hours,
                            sent_at=sent_at,
                        )
                    except Exception:
                        debug_logger.exception(
                            "Не удалось сохранить снимок сообщений "
                            "напоминания %s для автоудаления",
                            reminder["id"],
                        )
                if _same_reminder_slot(registry, reminder):
                    registry.mark_group_reminder_delivered(
                        reminder["id"],
                        event_date.isoformat(),
                        group_recipient,
                        message_refs=tuple(message_refs),
                        ttl_hours=ttl_hours,
                        sent_at=sent_at,
                        **({"queue_range_report": True} if range_week else {}),
                    )
                    if ttl_hours is not None and message_refs:
                        try:
                            registry.record_group_reminder_messages(
                                service_id,
                                reminder["id"],
                                event_date.isoformat(),
                                tuple(message_refs),
                                ttl_hours,
                                sent_at=sent_at,
                            )
                        except Exception:
                            debug_logger.exception(
                                "Не удалось запланировать удаление "
                                "отправленного напоминания %s",
                                reminder["id"],
                            )
                            await _notify_admin(
                                bot,
                                credentials.admin_tg_id,
                                "Групповое напоминание отправлено, но не "
                                "удалось запланировать его удаление. "
                                "Проверьте срок жизни и удалите сообщение "
                                "вручную.",
                                debug_logger,
                            )
                elif ttl_hours is not None and message_refs:
                    try:
                        _capture_and_schedule_group_reminder_messages(
                            registry,
                            service_id,
                            reminder["id"],
                            event_date.isoformat(),
                            tuple(message_refs),
                            ttl_hours,
                            debug_logger,
                        )
                    except Exception:
                        debug_logger.exception(
                            "Не удалось запланировать удаление частично "
                            "отправленного напоминания %s",
                            reminder["id"],
                        )
                        await _notify_admin(
                            bot,
                            credentials.admin_tg_id,
                            "Часть группового напоминания отправлена, но "
                            "не удалось запланировать её удаление. "
                            "Проверьте чат и удалите сообщения вручную.",
                            debug_logger,
                        )
                interaction_logger.info(
                    "Групповое уведомление служения %s отправлено на %s",
                    service_id,
                    event_date,
                )
    if max_due and current_group("max_chat_id", max_chat_id):
        from .max_api import MaxAPIError, max_failure_reason, message_parts, reminder_message_parts

        generation = None
        try:
            client = registry.max_client
            if max_preparation_failed:
                raise MaxAPIError("Не удалось проверить замены для MAX")
            layout = registry.max_group_reminder_layout(reminder_id, event_iso, max_chat_id)
            legacy_range = (
                _range_group_assignment_text(
                    registry, service_id, event_date, range_snapshot, contacts_by_name,
                    display_names, legacy_layout=True,
                ) if layout < 2 and range_week and not cancel_pending else None
            )
            legacy_fields = (
                resolve_assignment_fields(
                    registry, service_id, event_date, group_template,
                    datetime.now(tz).date(), reminder.get("task"),
                    legacy_layout=True, **source_context,
                ) if layout < 2 and not cancel_pending else field_values
            )
            if cancel_pending:
                desired_parts = []
            elif layout == 0:
                # Format 0 always showed task headings, regardless of the live label flag.
                legacy_options = {
                    **render_options, "assignment_fields": legacy_fields,
                    "task_assignments_text": legacy_range, "visible_task_labels": None,
                }
                max_text = _render_group_reminder(
                    group_template, reminder, service, assignments, contacts_by_name,
                    date_text, display_names,
                    **legacy_options,
                )
                max_date = date_text
                if legacy_range:
                    start, end = (event_date + timedelta(days=offset) for offset in range_snapshot[0])
                    max_date = f"{start:%d.%m.%Y} – {end:%d.%m.%Y}"
                    max_text = _render_group_reminder(
                        group_template, reminder, service, assignments, contacts_by_name,
                        max_date, display_names,
                        **legacy_options,
                    )
                    if legacy_range not in max_text:
                        max_text += "\n\n" + legacy_range
                elif "{task_assignments" not in group_template and not (
                    reminder.get("task") and "{task_responsibles" in group_template
                ):
                    max_text += "\n\n" + _render_group_reminder(
                        "{task_assignments}", reminder, service, assignments, contacts_by_name,
                        date_text, display_names,
                    )
                if max_date not in max_text:
                    max_text = f"🗓 {max_date}\n\n{max_text}"
                desired_parts = message_parts(max_text)
            elif layout == 1:
                max_date = date_text
                task = reminder.get("task")
                if legacy_range:
                    start, end = (event_date + timedelta(days=offset) for offset in range_snapshot[0])
                    max_date = f"{start:%d.%m.%Y} – {end:%d.%m.%Y}"
                    range_task = range_snapshot[1]
                    range_prefix = f"• {range_task}: "
                    max_assignments = "\n".join(
                        range_prefix + line.removeprefix("• ")
                        for line in legacy_range.splitlines()
                    )
                else:
                    scoped = {task: assignments[task]} if _reminder_task_names(reminder, assignments) else assignments
                    max_assignments = format_task_assignments(
                        scoped, contacts_by_name,
                        display_names=display_names, service_id=service["id"],
                        assignment_date=max_date,
                    )
                max_text = _render_group_reminder(
                    group_template, reminder, service, assignments, contacts_by_name,
                    max_date, display_names,
                    **{**render_options, "task_assignments_text": max_assignments,
                       "visible_task_labels": render_options["visible_task_labels"],
                       "assignment_fields": AssignmentFields(week=legacy_fields.dated_week, services=legacy_fields.dated_services)},
                )
                if max_assignments not in max_text:
                    if legacy_fields.coverage and legacy_range:
                        missing = _range_group_assignment_text(
                            registry, service_id, event_date, range_snapshot, contacts_by_name,
                            display_names, covered=legacy_fields.coverage, legacy_layout=True,
                        )
                        max_assignments = "\n".join(
                            range_prefix + line.removeprefix("• ") for line in missing.splitlines()
                        )
                    elif legacy_fields.coverage:
                        missing = {}
                        for name, info in scoped.items():
                            if task_is_informational(info):
                                continue
                            people = task_assignment_names(info)
                            absent = [person for person in people if
                                      (service_id, name, person, event_date, event_date) not in legacy_fields.coverage]
                            if absent or not people:
                                missing[name] = absent
                        max_assignments = format_task_assignments(
                            missing, contacts_by_name, display_names=display_names,
                            service_id=service_id, assignment_date=max_date,
                        ) if missing else ""
                    if max_assignments:
                        max_text += "\n\n" + max_assignments
                if max_date not in max_text:
                    max_text = f"🗓 {max_date}\n\n{max_text}"
                desired_parts = reminder_message_parts(max_text)
            else:
                desired_parts = reminder_message_parts(group_text)
            if current_max_reminder():
                parts, next_part, generation = registry.prepare_max_group_reminder(
                    reminder_id, event_iso, max_chat_id, desired_parts,
                    run_date=run_date, ordinary_only=_ordinary_only, last_day=last_max_day,
                    planned_at=planned_at,
                    grouped_text=layout == 2,
                    cancellation=cancel_pending,
                )
                if client is None:
                    raise MaxAPIError("Доставка в MAX не настроена")
                if generation is not None:
                    if next_part == len(parts) and current_max_reminder():
                        # The last accepted POST was retained for fresh rendering.
                        # Its version is still current: finish without reposting it.
                        registry.advance_max_group_reminder(
                            reminder_id, event_iso, max_chat_id, next_part,
                            generation=generation, complete=True, cancellation=cancel_pending,
                        )
                    for index in range(next_part, len(parts)):
                        receipt = await client.send_message(
                            max_chat_id, parts[index],
                            is_current=lambda index=index: current_max_reminder() and registry.max_group_reminder_pending(
                                reminder_id, event_iso, max_chat_id, generation=generation, index=index,
                            ),
                        )
                        if not receipt:
                            break
                        sent_at = datetime.now(timezone.utc)
                        mid = receipt if isinstance(receipt, str) else None
                        registry.pending_group_max_receipts[reminder_id, event_iso, max_chat_id] = (
                            generation, index, mid, sent_at,
                        )
                        # MAX мог принять сообщение, пока правило редактировали.
                        for attempt in range(3):
                            try:
                                complete = index == len(parts) - 1
                                if complete:
                                    try:
                                        complete = current_max_render()
                                    except Exception:
                                        debug_logger.error("Не удалось подтвердить актуальность принятой части MAX")
                                        complete = False
                                advanced = registry.advance_max_group_reminder(
                                    reminder_id, event_iso, max_chat_id, index,
                                    generation=generation, complete=complete, cancellation=cancel_pending,
                                    mid=mid, sent_at=sent_at,
                                )
                                break
                            except sqlite3.Error as exc:
                                if attempt == 2 or not isinstance(exc, sqlite3.OperationalError):
                                    debug_logger.warning("Запись подтверждения плановой отправки MAX отложена")
                                    advanced = False
                                    break
                                await asyncio.sleep(0.1 * (attempt + 1))
                        if not advanced:
                            break
        except Exception as exc:
            reason = max_failure_reason(exc)
            try:
                registry.retry_max_group_reminder(
                    reminder_id, event_iso, max_chat_id, reason, generation=generation,
                )
            except sqlite3.Error:
                debug_logger.error("Не удалось сохранить ошибку отправки MAX для напоминания %s", reminder_id)
            debug_logger.error("Групповое напоминание %s не доставлено в MAX (%s)", reminder_id, reason)
            await notify_admin(f"⚠️ Напоминание «{service['name']}» на {date_text} не доставлено в MAX.")
    if _max_retry is not None or (cancel_pending and (not empty_group_text or range_week)):
        return
    if group_chat_id is not None and registry.is_group_reminder_delivered(
        reminder["id"], event_date.isoformat(), group_recipient
    ):
        # Отчёт отдельно от группового сообщения: недоставленный ранее
        # отчёт отправится при следующем запуске, не повторяя группу.
        if range_week:
            await _send_range_report(
                bot, registry, service_id, event_date.isoformat(),
                credentials.admin_tg_id, debug_logger,
            )
            return
        if report_approval is None:
            return
        try:
            await send_admin_reports(
                bot, registry, service, event_date, report_assignments or assignments,
                credentials.admin_tg_id, debug_logger, TELEGRAM_TEXT_LIMIT,
                prepared_approval=report_approval,
                **({"source_sunday": report_source} if report_source else {}),
                **({"shared_ordinary": True} if shared_ordinary_report else {}),
            )
        except Exception:
            debug_logger.exception(
                "Не удалось подготовить отчёт админам служения %s", service_id,
            )


async def _retry_max_group_reminders(
    registry, scheduled_service_reminder, *, active=None, slots=None,
) -> None:
    by_chat: dict[int, list[dict]] = {}
    for pending in registry.pending_max_group_reminders():
        by_chat.setdefault(pending["chat_id"], []).append(pending)
    slots = slots if slots is not None else asyncio.Semaphore(4)

    async def retry_chat(reminders):
        async with slots:
            for pending in reminders:
                try:
                    await scheduled_service_reminder(
                        pending["service_id"], pending["reminder_id"],
                        date.fromisoformat(pending["run_date"]), max_retry=pending,
                    )
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Не удалось повторить групповое напоминание MAX %s", pending["reminder_id"],
                    )

    if active is None:
        await asyncio.gather(*(retry_chat(reminders) for reminders in by_chat.values()))
        return
    for chat_id, task in tuple(active.items()):
        if task.done():
            active.pop(chat_id)
    for chat_id, reminders in by_chat.items():
        if chat_id not in active:
            active[chat_id] = asyncio.create_task(retry_chat(reminders))


_ACTIVE_RANGE_REPORTS: set[tuple[str, str]] = set()


async def _send_range_report(bot, registry, service_id, source_sunday, admin_id, logger):
    key = service_id, source_sunday
    if key in _ACTIVE_RANGE_REPORTS:
        return
    _ACTIVE_RANGE_REPORTS.add(key)
    try:
        service = registry.get_service(service_id)
        if service is None or not service["enabled"]:
            return
        day = date.fromisoformat(source_sunday)
        generation = registry.pending_range_report_generation(*key)
        assignments = _range_report_assignments(registry, service_id, day)
        complete = await send_admin_reports(
            bot, registry, service, day, assignments, admin_id, logger,
            TELEGRAM_TEXT_LIMIT, source_sunday=source_sunday,
        )
        if complete and generation is not None:
            registry.finish_pending_range_report(*key, generation)
    except Exception:
        logger.exception(
            "Не удалось обновить отчёт служения %s за %s", service_id, source_sunday,
        )
    finally:
        _ACTIVE_RANGE_REPORTS.discard(key)


async def _expire_group_reminder_messages(
    bot: Bot,
    registry: ServiceRegistry,
    admin_id: int,
    now: datetime,
    debug_logger,
) -> None:
    try:
        reminder_journal.prune_bodies(registry, now)
    except sqlite3.Error:
        debug_logger.exception("Не удалось очистить тексты журнала напоминаний")
    try:
        registry.close_obsolete_max_journal_entries(now.date())
    except sqlite3.Error:
        debug_logger.exception("Не удалось закрыть устаревшие записи MAX")
    for capture in registry.list_group_reminder_expiry_captures():
        try:
            registry.record_group_reminder_messages(
                capture["service_id"],
                capture["reminder_id"],
                capture["event_date"],
                capture["message_refs"],
                capture["ttl_hours"],
                sent_at=capture["sent_at"],
            )
        except Exception:
            debug_logger.exception(
                "Не удалось повторно запланировать удаление напоминания %s",
                capture["reminder_id"],
            )
    async def expire_telegram(item):
        try:
            deleted = await bot.delete_message(
                item["chat_id"], item["message_id"]
            )
            if deleted is not True:
                failed_at = datetime.now(now.tzinfo or timezone.utc)
                registry.record_group_reminder_message_delete_error(
                    item["id"],
                    "Telegram не подтвердил удаление сообщения.",
                    failed_at,
                )
                debug_logger.warning(
                    "Telegram не подтвердил удаление группового "
                    "напоминания %s в чате %s",
                    item["reminder_id"], item["chat_id"],
                )
                return
        except TelegramBadRequest as exc:
            if "message to delete not found" in str(exc).lower():
                registry.complete_group_reminder_message_deletion(item["id"], missing=True)
                return
            warning = (
                f"Не удалось удалить групповое напоминание служения "
                f"«{item['service_id']}» на {item['event_date']}. "
                "Проверьте права бота и удалите сообщение вручную."
            )
            registry.record_group_reminder_message_delete_error(
                item["id"], str(exc), now, final=True, warning=warning,
            )
            debug_logger.error(
                "Не удалось удалить групповое напоминание %s в чате %s: %s",
                item["reminder_id"], item["chat_id"], exc,
            )
        except TelegramForbiddenError as exc:
            warning = (
                f"Бот не может удалить групповое напоминание служения "
                f"«{item['service_id']}» на {item['event_date']}. "
                "Удалите это сообщение вручную. Проверьте права бота "
                "для следующих автоудалений."
            )
            registry.record_group_reminder_message_delete_error(
                item["id"], str(exc), now, final=True, warning=warning,
            )
            debug_logger.error(
                "Нет прав удалить групповое напоминание %s в чате %s: %s",
                item["reminder_id"], item["chat_id"], exc,
            )
        except TelegramRetryAfter as exc:
            delay = max(1, int(exc.retry_after))
            registry.record_group_reminder_message_delete_error(
                item["id"],
                str(exc),
                datetime.now(now.tzinfo) if now.tzinfo else datetime.now(timezone.utc),
                retry_after=delay,
            )
            debug_logger.warning(
                "Telegram ограничил удаление напоминания %s; повтор через %s с",
                item["reminder_id"], delay,
            )
        except TelegramAPIError as exc:
            registry.record_group_reminder_message_delete_error(
                item["id"], str(exc),
                datetime.now(now.tzinfo or timezone.utc),
            )
            debug_logger.warning(
                "Временная ошибка удаления группового напоминания %s: %s",
                item["reminder_id"], exc,
            )
        except OSError as exc:
            registry.record_group_reminder_message_delete_error(
                item["id"], str(exc),
                datetime.now(now.tzinfo or timezone.utc),
            )
            debug_logger.warning(
                "Сетевая ошибка удаления группового напоминания %s: %s",
                item["reminder_id"], exc,
            )
        else:
            registry.complete_group_reminder_message_deletion(item["id"])

    for item in registry.list_due_group_reminder_messages(now):
        try:
            await expire_telegram(item)
        except sqlite3.Error:
            debug_logger.exception("Не удалось сохранить результат удаления Telegram №%s", item["id"])
    for warning in registry.list_group_reminder_expiry_warnings():
        if await _notify_admin(bot, admin_id, warning["message"], debug_logger):
            registry.complete_group_reminder_expiry_warning(
                warning["expiration_id"]
            )
    await reminder_journal.expire_max(
        registry, now, debug_logger,
        lambda text: _notify_admin(bot, admin_id, text, debug_logger),
    )


async def _process_user_reminder_schedule(
    bot: Bot,
    credentials,
    shm_dir: Path,
    tz,
    registry: ServiceRegistry,
    schedule_id: int,
    interaction_logger,
    debug_logger,
    *,
    run_date: date | None = None,
    state_cache: StateCache | None = None,
    backup_manager: BackupManager | None = None,
) -> None:
    schedule = registry.get_user_reminder_schedule(schedule_id)
    if (
        schedule is None
        or not schedule["schedule_enabled"]
        or not schedule["notifications_enabled"]
        or not schedule["service_enabled"]
    ):
        return
    if schedule["name"] is None:
        debug_logger.debug(
            "Личное расписание %s пропущено: пользователь больше не привязан "
            "к задаче %s",
            schedule_id,
            schedule["task"],
        )
        return
    run_date = run_date or scheduled_reminder_date(
        datetime.now(tz), schedule["reminder_time"]
    )
    event_date = run_date + timedelta(days=schedule["reminder_days"])
    event_iso = event_date.isoformat()
    if registry.is_user_reminder_delivered(schedule_id, event_iso):
        return

    try:
        approved_plan = _has_approved_schedule_for_event(
            registry, schedule["service_id"], event_date
        )
        approved_state = _approved_assignments_state(
            registry, schedule["service_id"], event_date
        )
        if not approved_plan:
            month_plan = registry.get_schedule_plan(
                schedule["service_id"], event_date.strftime("%Y-%m")
            )
            if month_plan is not None and month_plan["approved"] is not None:
                debug_logger.debug(
                    "Личное расписание %s пропущено: в утверждённом "
                    "графике нет события на %s", schedule_id, event_iso,
                )
                return
    except Exception:
        debug_logger.exception(
            "Не удалось проверить утверждённый график для личного "
            "расписания %s",
            schedule_id,
        )
        await _notify_admin(
            bot,
            credentials.admin_tg_id,
            f"Личное напоминание на {event_date:%d.%m.%Y} не отправлено: "
            "не удалось проверить, утверждён ли график в БД бота.",
            debug_logger,
        )
        return
    if not approved_plan:
        interaction_logger.warning(
            "Личное напоминание %s пропущено: график для %s на %s "
            "не утверждён",
            schedule_id, schedule["service_id"], event_date.strftime("%Y-%m"),
        )
        await _notify_unapproved_schedule(
            bot, credentials, registry, schedule["service_id"],
            event_date, debug_logger,
        )
        return

    try:
        assignments, event_found = await _load_service_task_assignments(
            credentials,
            shm_dir,
            tz,
            schedule["service_id"],
            debug_logger,
            only_date=event_date,
            return_event_found=True,
            services=registry.service_catalog(),
            registry=registry,
            backup_manager=backup_manager,
            require_approved_plan=True,
        )
    except Exception:
        debug_logger.exception(
            "Не удалось загрузить назначения для личного расписания %s",
            schedule_id,
        )
        return
    # Loading the plan can yield to a confirmed account change. Rebuild the
    # message from the same rule and the new contact, never a cached address.
    current = registry.get_user_reminder_schedule(schedule_id)
    if not current or any(current[key] != schedule[key] for key in (
        "service_id", "task", "name", "reminder_days", "reminder_time",
    )):
        return
    accounts = personal_accounts(registry, schedule["actor_id"])
    if not accounts or accounts[0] != current["actor_id"]:
        return
    _, _, one_off_recipients = approved_state
    recipients = one_off_recipients.get((schedule["task"], schedule["name"]))
    if current["actor_id"] != schedule["actor_id"]:
        # Compare the approved snapshot below with only this verified
        # address updated. Any other change still cancels delivery.
        for person in recipients or ():
            if person.get("telegram_id") == schedule["actor_id"]:
                person.update(telegram_id=current["actor_id"], username=current["username"])
    schedule = current
    reason = personal_reminder_block_reason(
        schedule, assignments, event_found=event_found, approved=approved_plan,
    )
    if reason is not None:
        debug_logger.debug("Личное расписание %s пропущено: %s", schedule_id, reason)
        return
    if recipients is not None and not any(
        person.get("telegram_id") == schedule["actor_id"] for person in recipients
    ):
        return

    service = registry.get_service(schedule["service_id"])
    if service is None or not service["enabled"]:
        return
    template = registry.resolve_text_for_user(
        schedule["actor_id"],
        schedule["service_id"],
        schedule["task"],
        service["personal_templates"],
        body=schedule.get("body"),
    )
    try:
        ambiguous_range_source = False
        try:
            range_source = source_sunday_for_event(
                registry,
                schedule["service_id"],
                event_date,
                schedule["task"],
                telegram_id=schedule["actor_id"],
            )
        except EventNoteResolutionError:
            range_source = None
            ambiguous_range_source = True
            debug_logger.warning(
                "Не удалось однозначно определить неделю личного напоминания "
                "%s; отправляется дата без подписи диапазона",
                schedule_id,
            )
        range_snapshot = (
            approved_range_week(
                registry, schedule["service_id"],
                date.fromisoformat(range_source),
            )
            if range_source else None
        )
        range_label = None
        if (
            range_snapshot is not None
            and range_snapshot[0][0] != range_snapshot[0][1]
        ):
            plan = registry.get_schedule_plan(
                schedule["service_id"], range_source[:7],
            )
            fixed = (
                (plan or {}).get("approved_fixed_days", {})
                .get(range_source, {}).get(schedule["task"], {})
            )
            source_day = date.fromisoformat(range_source)
            people = registry.readiness_people(schedule["service_id"])
            by_key = {person["key"]: person for person in people}
            fixed_keys = {
                key for key, offset in fixed.items()
                if source_day + timedelta(days=offset) == event_date
            }
            person_keys = {
                person["key"] for person in people
                if person.get("telegram_id") == schedule["actor_id"]
                and person["name"] == schedule["name"]
            }
            is_fixed_assignment = bool(person_keys.intersection(fixed_keys))
            if fixed_keys and not is_fixed_assignment:
                fixed_names = [
                    by_key.get(key, {}).get("name", key)
                    for key in fixed_keys
                ]
                replacements = registry.list_replacements(
                    schedule["service_id"], event_date.isoformat(),
                    source_sunday=range_source,
                )
                replacements = replacements_for_assignments(
                    {schedule["task"]: fixed_names}, replacements,
                )
                effective_fixed_names = apply_replacements(
                    {schedule["task"]: fixed_names}, replacements,
                ).get(schedule["task"], [])
                substitutes = unambiguous_contacts(
                    {**item, "name": item["new_name"]}
                    for item in replacements
                    if item["task"] == schedule["task"]
                )
                is_fixed_assignment = any(
                    person["name"] in effective_fixed_names
                    and person.get("telegram_id") == schedule["actor_id"]
                    for person in people
                ) or any(
                    substitutes.get((schedule["task"], name), {}).get("telegram_id") == schedule["actor_id"]
                    for name in effective_fixed_names
                )
            if not is_fixed_assignment:
                start = source_day + timedelta(days=range_snapshot[0][0])
                end = source_day + timedelta(days=range_snapshot[0][1])
                range_label = (
                    f"{start:%d.%m} ({WEEKDAYS[start.weekday()]}) – "
                    f"{end:%d.%m} ({WEEKDAYS[end.weekday()]})"
                )
        visible_date = range_label or f"{event_date:%d.%m.%Y}"
        text = template.format_map(
            _TemplateValues(
                name=display_name(schedule),
                task=schedule["task"],
                service_name=schedule["service_name"],
                sunday_date=visible_date,
                telegram_id=str(schedule["actor_id"]),
                username=schedule["username"],
                event_notes=(
                    ""
                    if ambiguous_range_source
                    else resolve_event_note(
                        registry, schedule["service_id"], event_date,
                        schedule["task"],
                        template=template,
                        public_url=credentials.yandex_public_url
                        if "{event_notes" in template else None,
                        **({"source_sunday": range_source} if range_source else {}),
                    )
                ),
            )
        )
    except (AttributeError, IndexError, KeyError, ValueError, sqlite3.Error) as exc:
        debug_logger.exception(
            "Некорректный личный текст для расписания %s", schedule_id
        )
        await _notify_admin(
            bot,
            credentials.admin_tg_id,
            f"Личное уведомление для задачи «{schedule['task']}» "
            f"не отправлено: {type(exc).__name__}.",
            debug_logger,
        )
        return
    # Заголовок всегда: к чему относятся «Принял» / «Не смогу», даже если
    # текст напоминания свой.
    header = personal_reminder_header(
        schedule["service_name"], schedule["task"], visible_date,
        registry.list_service_tasks(schedule["service_id"]),
    )
    body_text = text.removeprefix("🔔").strip()
    text = f"{header}\n{body_text}"
    if _utf16_length(text) > TELEGRAM_TEXT_LIMIT:
        # Поля шаблона раздули текст: напоминание всё равно уходит,
        # сокращённым, — иначе человек остался бы без него.
        while body_text and _utf16_length(f"{header}\n{body_text}…") > TELEGRAM_TEXT_LIMIT:
            body_text = body_text[: max(len(body_text) - 200, 0)]
        text = f"{header}\n{body_text}…"
    if _utf16_length(text) > TELEGRAM_TEXT_LIMIT:
        await _notify_admin(
            bot,
            credentials.admin_tg_id,
            f"Личное уведомление для задачи «{schedule['task']}» "
            f"превышает лимит Telegram и не отправлено.",
            debug_logger,
        )
        return

    # Ответ уже дан («Принял» или «Не смогу») — повторно не напоминаем.
    if any(registry.get_confirmation(
        schedule["service_id"], event_iso, schedule["task"], account
    ) for account in accounts):
        return
    send_kwargs = {
        "reply_markup": build_personal_answer_kb(
            schedule["service_id"], event_date, schedule["task"]
        )
    }
    try:
        still_approved = _has_approved_schedule_for_event(
            registry, schedule["service_id"], event_date
        )
        same_assignments = approved_state == _approved_assignments_state(
            registry, schedule["service_id"], event_date
        )
    except Exception:
        debug_logger.exception(
            "Не удалось повторно проверить утверждённый график для "
            "личного расписания %s",
            schedule_id,
        )
        await _notify_admin(
            bot,
            credentials.admin_tg_id,
            f"Личное напоминание на {event_date:%d.%m.%Y} не отправлено: "
            "не удалось повторно проверить утверждённый график в БД бота.",
            debug_logger,
        )
        return
    if not still_approved:
        await _notify_unapproved_schedule(
            bot, credentials, registry, schedule["service_id"],
            event_date, debug_logger,
        )
        return
    if not same_assignments:
        debug_logger.info(
            "Утверждённые назначения личного расписания %s изменились "
            "во время подготовки — отправка отменена", schedule_id,
        )
        return
    if (registry.get_user_reminder_schedule(schedule_id) != schedule
            or registry.is_user_reminder_delivered(schedule_id, event_iso)):
        return
    if recipients is None:
        # A rule identifies its subscriber, but a name-only assignment may
        # match multiple subscribers. Only a scoped, unique contact is safe.
        if not registry.contact_name_among(
            schedule["service_id"], schedule["task"], [schedule["name"]],
            schedule["actor_id"], event_date=event_iso,
        ):
            return
    try:
        sent_message = await send_telegram_screen(
            bot.send_message,
            schedule["actor_id"],
            text,
            limit=TELEGRAM_TEXT_LIMIT,
            **send_kwargs,
        )
    except Exception as exc:
        debug_logger.exception(
            "Не удалось отправить личное расписание %s", schedule_id
        )
        await _notify_admin(
            bot,
            credentials.admin_tg_id,
            f"Не удалось отправить личное уведомление для "
            f"{schedule['name']}: {type(exc).__name__}.",
            debug_logger,
        )
        return

    registry.mark_user_reminder_delivered(schedule_id, event_iso)
    interaction_logger.info(
        "Личное уведомление отправлено: service=%s task=%s tg_id=%s "
        "event_date=%s schedule_id=%s",
        schedule["service_id"],
        schedule["task"],
        schedule["actor_id"],
        event_iso,
        schedule_id,
    )


async def _prepare_service_test_previews(
    service_id: str,
    credentials,
    shm_dir: Path,
    tz,
    registry: ServiceRegistry,
    debug_logger,
    group_template: str | None = None,
    personal_templates: dict[str, str] | None = None,
    backup_manager: BackupManager | None = None,
) -> dict:
    sunday_date = _next_sunday_in_tz(tz)
    service = registry.get_service(service_id)
    if service is None:
        raise ValueError(f"Служение '{service_id}' не найдено")
    assignments = await _load_service_task_assignments(
        credentials,
        shm_dir,
        tz,
        service_id,
        debug_logger,
        only_date=sunday_date,
        services=registry.service_catalog(),
        registry=registry,
        backup_manager=backup_manager,
    )
    contacts = registry.list_responsible_contacts(
        credentials.admin_tg_id, service_id
    )
    contacts_by_name = unambiguous_contacts(contacts)
    contacts_by_name.update(registry.one_off_contacts(service_id, sunday_date))
    rendered_assignment_names: dict[str, list[str]] = {}
    personal_messages = []
    issues = []
    sunday_str = sunday_date.strftime("%d.%m.%Y")
    templates = (
        service["personal_templates"]
        if personal_templates is None
        else personal_templates
    )
    for task, task_info in assignments.items():
        if task_is_informational(task_info):
            if any(contact["task"] == task for contact in contacts):
                debug_logger.debug(
                    "Информационная задача исключена из предпросмотра "
                    "привязок: %s",
                    task,
                )
            continue
        names = task_assignment_names(task_info)
        for name in names:
            contact = contacts_by_name.get((task, name))
            if not contact:
                rendered_assignment_names.setdefault(task, []).append(name)
                issues.append(
                    f"Не привязан Telegram-пользователь: {task} — {name}"
                )
                telegram_id = ""
                username = ""
            else:
                username = contact["username"]
                telegram_id = str(contact["telegram_id"])
                rendered_assignment_names.setdefault(task, []).append(name)
            template = templates.get(
                task,
                "{name}, вы назначены на задачу «{task}» службы "
                "«{service_name}» на {sunday_date}.",
            )
            try:
                personal_text = template.format_map(
                    _TemplateValues(
                        name=display_name(contact, name),
                        task=task,
                        service_name=service["name"],
                        sunday_date=sunday_str,
                        telegram_id=telegram_id,
                        username=username,
                        event_notes=resolve_event_note(
                            registry, service_id, sunday_date, task, template=template,
                            public_url=credentials.yandex_public_url if "{event_notes" in template else None,
                        ),
                    )
                )
            except (AttributeError, IndexError, KeyError, ValueError) as exc:
                raise ValueError(
                    f"Некорректный личный шаблон для задачи «{task}» "
                    f"служения «{service['name']}»"
                ) from exc
            personal_messages.append(
                {
                    "task": task,
                    "name": name,
                    "telegram_id": telegram_id,
                    "text": personal_text,
                }
            )
    if not rendered_assignment_names:
        issues.append("В актуальном графике для службы нет назначенных задач.")
    assignment_text = format_task_assignments(
        rendered_assignment_names,
        contacts_by_name,
        display_names=registry.service_display_names(service["id"]),
        service_id=service["id"], visible_task_labels=group_task_labels(registry, service["id"]),
    )
    effective_group_template = (
        service["group_template"]
        if group_template is None
        else group_template
    ) or (
        "{service_name} — {sunday_date}\n{task_assignments}"
    )
    try:
        field_values = resolve_assignment_fields(
            registry, service_id, sunday_date, effective_group_template,
            datetime.now(tz).date(),
        )
        issues.extend(field_values.warnings)
        group_text = effective_group_template.format_map(
            _TemplateValues(
                service_name=service["name"],
                sunday_date=sunday_str,
                task_assignments=assignment_text,
                week_task_assignments=field_values.week,
                service_assignments=field_values.services,
                informational_notes=format_informational_notes(assignments, service["id"]),
                event_notes=resolve_event_note(
                    registry, service_id, sunday_date, template=effective_group_template,
                    include_scheduled=False,
                    public_url=(
                        credentials.yandex_public_url
                        if "{event_notes" in effective_group_template else None
                    ),
                ),
            )
        )
    except (AttributeError, IndexError, KeyError, ValueError) as exc:
        raise ValueError(
            f"Некорректный групповой шаблон служения «{service['name']}»"
        ) from exc
    example_group_template = (
        "Напоминание о служении «{service_name}» в воскресенье "
        "{sunday_date}:\n{task_assignments}"
    )
    example_group_text = example_group_template.format_map(
        _TemplateValues(
            service_name=service["name"],
            sunday_date=sunday_str,
            task_assignments=assignment_text,
            informational_notes=format_informational_notes(assignments, service["id"]),
        )
    )
    return {
        "sunday_date": sunday_date,
        "group_text": group_text,
        "example_group_template": example_group_template,
        "example_group_text": example_group_text,
        "personal_messages": personal_messages,
        "issues": issues,
    }


async def _process_upcoming_sunday(
    bot: Bot,
    credentials,
    templates: dict,
    state_cache: StateCache,
    shm_dir: Path,
    interaction_logger,
    debug_logger,
    tz,
    service_registry=None,
    backup_manager: BackupManager | None = None,
) -> None:
    delivery_group_chat_id = credentials.group_chat_id
    if service_registry is not None:
        assembly = service_registry.get_service("assembly")
        if assembly is None:
            raise RuntimeError("В реестре не настроено служение «Собрание»")
        if not assembly["enabled"]:
            interaction_logger.info(
                "Рассылка «Собрания» пропущена: служение отключено в реестре"
            )
            return
        delivery_group_chat_id = assembly["group_chat_id"]
        if delivery_group_chat_id is None:
            await _notify_admin(
                bot,
                credentials.admin_tg_id,
                "Рассылка «Собрания» не выполнена: не задан ID группового чата.",
                debug_logger,
            )
            return

    sunday_date = _next_sunday_in_tz(tz)
    sunday_iso = sunday_date.isoformat()
    if state_cache.matches_week(
        sunday_iso,
        delivery_group_chat_id,
        legacy_group_chat_id=credentials.group_chat_id,
    ):
        interaction_logger.info("Рассылка для %s уже отправлена", sunday_iso)
        return

    directory_fd = open_private_directory(shm_dir, create=True)
    os.close(directory_fd)
    file_fd, file_name = tempfile.mkstemp(
        prefix=".reminder-delivery-", suffix=".xlsx", dir=shm_dir
    )
    os.close(file_fd)
    xlsx_path = Path(file_name)
    debug_logger.info("Подготовка рассылки на %s", sunday_iso)

    try:
        await _download_schedule(
            credentials.yandex_public_url,
            xlsx_path,
            debug_logger,
            backup_manager=backup_manager,
            cache_dir=shm_dir / "schedule-source",
        )
        schedule = parse_schedule(xlsx_path, sunday_date, debug_logger)
        people = parse_people(xlsx_path, debug_logger)
        assignment_issues = [
            f"На {sunday_date:%d.%m.%Y} не найдено назначение для роли «{role}»"
            for role in ROLES
            if role not in schedule
        ]
        assignments = resolve_assignments(
            schedule, people, debug_logger, assignment_issues
        )
    except Exception as exc:
        debug_logger.exception(
            "Не удалось подготовить расписание на %s", sunday_iso
        )
        await _notify_admin(
            bot,
            credentials.admin_tg_id,
            (
                f"Не удалось загрузить или разобрать расписание "
                f"на {sunday_date:%d.%m.%Y}: {type(exc).__name__}: {exc}"
            ),
            debug_logger,
        )
        raise
    finally:
        xlsx_path.unlink(missing_ok=True)

    if assignment_issues:
        await _notify_admin(
            bot,
            credentials.admin_tg_id,
            (
                f"Неполные данные расписания на {sunday_date:%d.%m.%Y}. "
                "Рассылка продолжится для найденных участников. "
                + "; ".join(assignment_issues)
            ),
            debug_logger,
        )

    state = _build_state(assignments, delivery_group_chat_id)
    state["sunday_date"] = sunday_iso
    state = _merge_week_state(
        state_cache.state,
        state,
        delivery_group_chat_id,
        legacy_group_chat_id=credentials.group_chat_id,
    )
    state_cache.replace(state)

    try:
        general_delivery_complete = await send_assignments(
            bot=bot,
            group_chat_id=delivery_group_chat_id,
            admin_id=credentials.admin_tg_id,
            assignments=assignments,
            state=state,
            templates=templates,
            sunday_str=sunday_date.strftime("%d.%m.%Y"),
            sunday_iso=sunday_iso,
            interaction_logger=interaction_logger,
            debug_logger=debug_logger,
            save_state=state_cache.save,
            user_notifications_enabled=(
                (
                    lambda telegram_id: (
                        service_registry.get_user_notifications_enabled(
                            telegram_id, "assembly"
                        )
                    )
                )
                if service_registry is not None
                else None
            ),
            send_personal_notifications=service_registry is None,
        )
        state["complete"] = (
            not assignment_issues
            and general_delivery_complete
            and state.get("general_sent") is True
            and all(
                participant.get("delivered") is True
                or participant.get("notification_skipped") is True
                for participant in state["participants"].values()
                if participant.get("tg_id")
                and not participant.get("is_informational", False)
            )
            and all(
                participant.get("tg_id")
                for participant in state["participants"].values()
                if not participant.get("is_informational", False)
            )
        )
        state_cache.save()
        if state["complete"]:
            interaction_logger.info("Рассылка для %s успешно завершена", sunday_iso)
        else:
            interaction_logger.info(
                "Рассылка для %s частично выполнена; незавершённые отправки "
                "будут повторены при следующем запуске",
                sunday_iso,
            )
    except Exception:
        debug_logger.exception("Не удалось отправить рассылку для %s", sunday_iso)
        raise


def _cancel_shutdown_tasks(tasks, cancelled):
    for task in tuple(tasks):
        if task is not asyncio.current_task() and not task.done() and task not in cancelled:
            cancelled.add(task)
            task.cancel()


async def _drain_shutdown_tasks(tasks, logger, *, deadline, limit=None, cancelled=None):
    if cancelled is None:
        cancelled = set()
    tasks = set(tasks)
    tasks.discard(asyncio.current_task())
    if not tasks:
        return
    timeout = max(0, deadline - asyncio.get_running_loop().time())
    if limit is not None:
        timeout = min(limit, timeout)
    _done, pending = await asyncio.wait(tasks, timeout=timeout)
    if pending:
        logger.info("Останавливаем незавершённые задачи: %s", len(pending))
        _cancel_shutdown_tasks(pending, cancelled)
    if pending:
        # Bound cleanup too: HTTP requests may otherwise outlive manage.sh's
        # 35-second stop budget. Durable journals preserve unfinished effects.
        _done, pending = await asyncio.wait(
            pending, timeout=max(0, deadline + 10 - asyncio.get_running_loop().time()),
        )
        for task in pending:
            task.cancel()
            task.add_done_callback(lambda task: None if task.cancelled() else task.exception())
    await asyncio.gather(*(task for task in tasks if task.done()), return_exceptions=True)


async def _drain_update_handlers(dispatcher, logger, *, timeout=10, deadline=None, cancelled=None):
    """Drain older aiogram polling handlers within the shared shutdown budget."""
    if deadline is None:
        deadline = asyncio.get_running_loop().time() + timeout
    await _drain_shutdown_tasks(
        getattr(dispatcher, "_handle_update_tasks", ()), logger, deadline=deadline, limit=timeout, cancelled=cancelled,
    )


async def _drain_shutdown_work(dispatcher, background, active_jobs, logger, *, deadline, handler_timeout=10):
    cancelled = set()
    _cancel_shutdown_tasks(background, cancelled)
    loop = asyncio.get_running_loop()
    cutoff = loop.call_at(deadline, _cancel_shutdown_tasks, active_jobs, cancelled)
    try:
        await asyncio.sleep(0)  # Let already submitted jobs enter the active set.
        try:
            await _drain_update_handlers(dispatcher, logger, timeout=handler_timeout,
                                         deadline=deadline, cancelled=cancelled)
        finally:
            await asyncio.gather(
                _drain_shutdown_tasks(background, logger, deadline=deadline, limit=0, cancelled=cancelled),
                _drain_shutdown_tasks(active_jobs, logger, deadline=deadline, cancelled=cancelled),
            )
            await _drain_shutdown_tasks(pending_report_sends(), logger, deadline=deadline, cancelled=cancelled)
    finally:
        cutoff.cancel()


async def _recover_reminder_journal(registry, logger) -> None:
    """Restore delivery receipts before polling or scheduling any new sends."""
    for attempt in range(3):
        try:
            reminder_journal.recover_interrupted(registry)
            return
        except sqlite3.Error as exc:
            if attempt == 2:
                raise RuntimeError(
                    "Не удалось восстановить журнал напоминаний за три попытки. Запуск остановлен."
                ) from exc
            logger.warning("Повтор восстановления журнала после ошибки SQLite, попытка %s", attempt + 2)
            await asyncio.sleep(0.5 * (2 ** attempt))


async def _prepare_team(registry, environment, revision, credentials, logger) -> bool:
    """Finish the registry migration before enabling the embedded team editor."""
    from .identity_rehearsal import prepare_catalog

    if revision is None and environment == "test":
        logger.warning("TEST без SHA сборки. Новая миграция отключена.")
        return False
    comparison = await asyncio.to_thread(
        prepare_catalog, registry, environment=environment, revision=revision,
    )
    logger.info("Сверка состава и истории %s: %s", environment.upper(), comparison)
    return bool(credentials.report_url and credentials.report_port)


async def _run_locked(args: CliArgs) -> None:
    shm_dir = Path(args.shm_dir)
    log_dir = Path(args.log_dir)
    for directory in (shm_dir, log_dir):
        directory_fd = open_private_directory(directory, create=True)
        os.close(directory_fd)

    interaction_logger, debug_logger = setup_loggers(
        log_dir, trace=getattr(args, "trace", False)
    )
    if getattr(args, "trace", False):
        debug_logger.info("Отслеживание навигации (TRACE) включено")
    credentials = load_credentials()
    templates = load_templates()
    from .system_info import SystemInfo
    system_info = SystemInfo.create(PROJECT_DIR)
    tz = get_tz(credentials.timezone)
    try:
        backup_manager = BackupManager(
            environment_name(PROJECT_DIR),
            shm_dir,
            tz,
            debug_logger,
            registry_path=service_registry_path(),
        )
    except RuntimeError as exc:
        if system_info.environment == "prod":
            raise
        debug_logger.warning("Резервирование отключено: %s", exc)
        backup_manager = None
    change_callback = backup_manager.mark_dirty if backup_manager else None
    state_cache = StateCache(
        shm_dir / "reminder_state_cache.json", on_change=change_callback
    )
    service_registry = ServiceRegistry(
        service_registry_path(), on_change=change_callback
    )
    registry_context_group_chat_id = credentials.group_chat_id
    try:
        service_registry.initialize(
            credentials.admin_tg_id, credentials.group_chat_id
        )
        assembly = service_registry.get_service("assembly")
        if assembly and assembly["group_chat_id"] is not None:
            registry_context_group_chat_id = assembly["group_chat_id"]
    except Exception:
        if backup_manager and backup_manager.environment in {"test", "prod"}:
            raise
        debug_logger.exception(
            "Не удалось инициализировать реестр служений; "
            "продолжаем запуск существующих напоминаний без него"
        )
        service_registry = None
    team_enabled = False
    if backup_manager and service_registry is not None:
        team_enabled = await _prepare_team(
            service_registry, backup_manager.environment, system_info.build_sha, credentials, debug_logger,
        )
    jobs = load_schedule() if service_registry is None else []
    pid_file = _pid_path(shm_dir)
    bot = None
    dp = None
    scheduler = None
    max_resources = AsyncExitStack()
    max_delivery_task: asyncio.Task | None = None
    max_reminder_retry_task: asyncio.Task | None = None
    nightly_backup_task: asyncio.Task | None = None
    schedule_refresh_task: asyncio.Task | None = None
    storage_check_task: asyncio.Task | None = None
    commands_task: asyncio.Task | None = None
    pid_created = False
    active_jobs: set[asyncio.Task[None]] = set()
    shutdown_started = False
    service_reminder_locks: dict[tuple[str, date], asyncio.Lock] = {}
    user_reminder_locks: dict[tuple[int, date], asyncio.Lock] = {}

    try:
        bot = Bot(
            token=credentials.bot_token,
            session=(
                _TelegramProxySession(proxy=credentials.telegram_proxy_url)
                if credentials.telegram_proxy_url is not None else None
            ),
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        dp = Dispatcher(storage=MemoryStorage())
        context = SimpleNamespace(
            bot=bot,
            group_chat_id=registry_context_group_chat_id,
            admin_id=credentials.admin_tg_id,
            timezone=tz,
            state_cache=state_cache,
            interaction_logger=interaction_logger,
            debug_logger=debug_logger,
            confirmation_locks={},
            service_registry=service_registry,
            system_info=system_info,
            report_url=None,
            schedule_source_key=hashlib.sha256(credentials.yandex_public_url.encode()).hexdigest(),
        )
        if service_registry is not None:
            service_registry.schedule_source_key = context.schedule_source_key

        async def prepare_test_previews() -> dict:
            return await _prepare_test_notification_previews(
                credentials, templates, shm_dir, tz, debug_logger,
                backup_manager=backup_manager,
            )

        async def load_service_task_assignments(
            service_id: str,
            *,
            force: bool = False,
        ) -> dict[str, dict[str, object]]:
            if not force:
                today = datetime.now(tz).date()
                next_month = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
                end = (next_month + timedelta(days=32)).replace(day=1) - timedelta(days=1)
                events = _approved_service_events(
                    service_registry, credentials.yandex_public_url,
                    today.replace(day=1), end,
                )
                return _service_event_assignments([
                    event for event in events if event.service_id == service_id
                ])
            return await _load_service_task_assignments(
                credentials, shm_dir, tz, service_id, debug_logger,
                services=(
                    service_registry.service_catalog()
                    if service_registry is not None else None
                ),
                registry=service_registry,
                # Сверка из бота — только состав этого служения; плановые
                # загрузки графика обновляют состав всех служений.
                own_roster_only=True,
                backup_manager=backup_manager,
            )

        async def prepare_service_test_previews(
            service_id: str,
            group_template: str | None = None,
            personal_templates: dict[str, str] | None = None,
        ) -> dict:
            if service_registry is None:
                raise ValueError("Реестр настроек служений недоступен")
            return await _prepare_service_test_previews(
                service_id,
                credentials,
                shm_dir,
                tz,
                service_registry,
                debug_logger,
                group_template,
                personal_templates,
                backup_manager=backup_manager,
            )

        async def prepare_group_reminder_preview(
            reminder_id: int,
            body: str | None = None,
            *,
            manual: bool = False,
        ) -> dict:
            if service_registry is None:
                raise ValueError("Реестр настроек служений недоступен")
            return await get_group_reminder_preview(
                reminder_id,
                credentials,
                shm_dir,
                tz,
                service_registry,
                debug_logger,
                body=body,
                manual=manual,
                backup_manager=backup_manager,
            )

        context.prepare_test_previews = prepare_test_previews
        context.load_service_task_assignments = load_service_task_assignments
        context.reminder_task_weeks = lambda reminder, event_day: sorted(
            _ordinary_task_sources(
                service_registry, reminder["service_id"], reminder, date.fromisoformat(event_day),
            )[1]
        )
        context.group_preview_state = lambda service_id, event_day, source_sunday=None: _group_preview_state(
            service_registry, credentials.yandex_public_url, service_id,
            date.fromisoformat(event_day),
            date.fromisoformat(source_sunday) if source_sunday else None,
        )
        context.assignment_fields_state = lambda service_id, event_day, template, task, source_sunday=None: (
            resolve_assignment_fields(
                service_registry, service_id, date.fromisoformat(event_day),
                template, datetime.now(tz).date(), task,
                **({"source_sunday": source_sunday} if source_sunday else {}),
            ).state
        )
        context.schedule_candidate_version = lambda: source_version(
            credentials.yandex_public_url, shm_dir / "schedule-source"
        )

        upcoming_cache: dict[str, Any] = {
            "loaded_at": None, "events": [], "until": None, "since": None,
        }
        upcoming_lock = asyncio.Lock()

        async def load_upcoming_service_events(
            force: bool = False, until: date | None = None,
            since: date | None = None, with_replacements: bool = True,
            excel_only: bool = False, approved_only: bool | None = None,
            source_out: dict[str, str] | None = None,
            *, excel_candidate: bool = False, required_month: date | None = None,
        ) -> list:
            # Утверждённый график читается только из БД. Кэш ниже нужен
            # для Excel-кандидатов; force обновляет проверку источника.
            today = datetime.now(tz).date()
            limit = until or today + timedelta(days=UPCOMING_WEEKS_DEFAULT * 7)
            start = min(since or today, today)
            month_start = today.replace(day=1)
            if approved_only is None:
                approved_only = not excel_only
            if approved_only:
                if excel_only:
                    raise ValueError(
                        "Нельзя одновременно запросить Excel-кандидат "
                        "и только утверждённые графики"
                    )
                return _approved_service_events(
                    service_registry, credentials.yandex_public_url, start, limit,
                    with_replacements=with_replacements,
                )

            def window(events: list) -> list:
                if source_out is not None and upcoming_cache.get("digest") is not None:
                    source_out["digest"] = upcoming_cache["digest"]
                selected = [
                    event for event in events
                    if start <= event.event_date <= limit
                ]
                # excel_only — лист как есть («📥 Загрузить» в боте).
                if excel_only:
                    if approved_only:
                        raise ValueError(
                            "Нельзя одновременно запросить Excel-кандидат "
                            "и только утверждённые графики"
                        )
                    return selected
                # Для сводок исключаем месяцы без утверждённого графика.
                # Проверка каждый раз использует актуальное состояние БД;
                # кэш содержит только исходные Excel-события.
                selected = _apply_bot_plans(
                    selected, service_registry, start, limit,
                    approved_only=approved_only,
                )
                # with_replacements=False — график как в файле (замены
                # вызывающий применит сам, например к своему кэшу).
                if not with_replacements:
                    return selected
                return _apply_event_replacements(selected, service_registry)

            async with upcoming_lock:
                loaded_at = upcoming_cache["loaded_at"]
                if (
                    not force
                    and upcoming_cache.get("required_month") == required_month
                    and upcoming_cache.get("excel_candidate") == excel_candidate
                    and loaded_at is not None
                    and time.monotonic() - loaded_at
                    < UPCOMING_EVENTS_CACHE_SECONDS
                    # После смены месяца кэш может не покрывать окно.
                    and upcoming_cache["until"] is not None
                    and upcoming_cache["until"] >= limit
                    and upcoming_cache.get("since") is not None
                    and upcoming_cache["since"] <= start
                ):
                    # Замены — из базы при каждом чтении: кэш хранит график.
                    return window(upcoming_cache["events"])
                next_month = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
                end_of_next_month = (
                    (next_month + timedelta(days=32)).replace(day=1)
                    - timedelta(days=1)
                )
                loaded_source: dict[str, str] = {}
                events = await _load_upcoming_service_events(
                    credentials, shm_dir, tz, debug_logger,
                    weeks=UPCOMING_WEEKS_DEFAULT,
                    services=(
                        service_registry.service_catalog()
                        if service_registry is not None else None
                    ),
                    until=max(end_of_next_month, limit),
                    since=min(month_start, start),
                    backup_manager=backup_manager,
                    force=force,
                    registry=service_registry,
                    source_out=loaded_source,
                    excel_candidate=excel_candidate, required_month=required_month,
                )
                upcoming_cache.update(
                    loaded_at=time.monotonic(), events=events,
                    excel_candidate=excel_candidate, required_month=required_month,
                    until=max(end_of_next_month, limit),
                    since=min(month_start, start),
                    digest=loaded_source.get("digest"),
                )
                return window(events)

        context.load_upcoming_service_events = load_upcoming_service_events
        context.prepare_service_test_previews = prepare_service_test_previews
        context.get_group_reminder_preview = prepare_group_reminder_preview

        async def prepare_template_preview(
            service_id: str, kind: str, template: str | None
        ) -> dict:
            if service_registry is None:
                raise ValueError("Реестр настроек служений недоступен")
            return await get_template_preview(
                service_id,
                kind,
                template,
                credentials,
                shm_dir,
                tz,
                service_registry,
                debug_logger,
                backup_manager=backup_manager,
            )

        context.get_template_preview = prepare_template_preview
        register(dp, context)

        if backup_manager is not None:
            async def notify_backup_failure(
                message: str, delivered_ids: set[int],
            ) -> None:
                await _notify_super_admins(
                    bot, service_registry, message, debug_logger,
                    primary_admin_id=credentials.admin_tg_id,
                    delivered_ids=delivered_ids,
                )

            backup_manager.set_failure_callback(notify_backup_failure)

            async def download_backup_schedule(path: Path) -> None:
                await _download_backup_schedule(
                    credentials.yandex_public_url,
                    path,
                    debug_logger,
                    shm_dir=shm_dir,
                    registry=service_registry,
                )

        legacy_registry_notice = {"sent": False}

        async def scheduled_job() -> None:
            task = asyncio.current_task()
            if task is not None:
                active_jobs.add(task)
            try:
                if service_registry is None:
                    debug_logger.error(
                        "Старая рассылка «Собрания» пропущена: не удалось "
                        "проверить утверждённый график в БД бота"
                    )
                    if not legacy_registry_notice["sent"]:
                        legacy_registry_notice["sent"] = await _notify_admin(
                            bot,
                            credentials.admin_tg_id,
                            "Рассылка «Собрания» приостановлена: не удалось "
                            "проверить утверждённый график в БД бота. "
                            "Проверьте журнал и состояние базы.",
                            debug_logger,
                        )
                    return
                await _process_upcoming_sunday(
                    bot=bot,
                    credentials=credentials,
                    templates=templates,
                    state_cache=state_cache,
                    backup_manager=backup_manager,
                    shm_dir=shm_dir,
                    interaction_logger=interaction_logger,
                    debug_logger=debug_logger,
                    tz=tz,
                    service_registry=service_registry,
                )
            finally:
                if task is not None:
                    active_jobs.discard(task)

        scheduler = build_scheduler(
            tz=tz,
            jobs=jobs,
            callback=scheduled_job,
            debug_logger=debug_logger,
        )
        if service_registry is not None:
            async def record_release_info():
                if await asyncio.to_thread(system_info.record_confirmed_install, service_registry):
                    scheduler.remove_job("system-release-info")

            scheduler.add_job(
                record_release_info, "interval", seconds=10, id="system-release-info",
                replace_existing=True, coalesce=True, max_instances=1,
                next_run_time=datetime.now(tz),
            )

            async def refresh_public_release_metadata():
                try:
                    await system_info.refresh_release_metadata(service_registry)
                except Exception:
                    # Missing public metadata must not delay bot startup/delivery.
                    debug_logger.debug("Сведения GitHub о релизе пока недоступны", exc_info=True)

            scheduler.add_job(
                refresh_public_release_metadata, "interval", seconds=600,
                id="system-public-release-metadata", replace_existing=True,
                coalesce=True, max_instances=1, next_run_time=datetime.now(tz),
            )

            async def scheduled_service_reminder(
                service_id: str,
                reminder_id: int,
                scheduled_run_date: date | None = None,
                *,
                max_retry: dict | None = None,
            ) -> None:
                reminder = service_registry.get_group_reminder(reminder_id)
                if reminder is None:
                    debug_logger.warning(
                        "Запланированное групповое напоминание %s не найдено",
                        reminder_id,
                    )
                    return
                run_date = scheduled_run_date or scheduled_reminder_date(
                    datetime.now(tz), reminder["reminder_time"]
                )
                event_date = run_date + timedelta(
                    days=reminder["reminder_days"]
                )
                lock = service_reminder_locks.setdefault(
                    (service_id, event_date), asyncio.Lock()
                )
                task = asyncio.current_task()
                if task is not None:
                    active_jobs.add(task)
                try:
                    async with lock:
                        await _process_service_reminder(
                            bot,
                            credentials,
                            shm_dir,
                            tz,
                            service_registry,
                            service_id,
                            reminder_id,
                            interaction_logger,
                            debug_logger,
                            run_date=run_date,
                            state_cache=state_cache,
                            backup_manager=backup_manager,
                            **({
                                "_max_retry": max_retry,
                                "_ordinary_only": bool(max_retry["ordinary_only"]),
                            } if max_retry is not None else {}),
                        )
                except Exception:
                    debug_logger.exception(
                        "Ошибка обработки напоминания служения %s",
                        service_id,
                    )
                    if max_retry is None:
                        await _notify_admin(
                            bot,
                            credentials.admin_tg_id,
                            f"Ошибка обработки напоминания служения "
                            f"«{service_id}». Подробности записаны в журнал.",
                            debug_logger,
                        )
                finally:
                    if task is not None:
                        active_jobs.discard(task)

            async def refresh_service_reminders() -> None:
                if service_registry is None or scheduler is None:
                    return
                # Напоминания с завершённым периодом выключаются (этап 4.2).
                period_end_offsets = _group_reminder_period_end_offsets(
                    service_registry, debug_logger,
                )
                expired = service_registry.disable_expired_group_reminders(
                    datetime.now(tz).date(),
                    period_end_offsets=period_end_offsets,
                )
                if expired:
                    interaction_logger.info(
                        "Период напоминаний завершён, выключены: %s",
                        ", ".join(map(str, expired)),
                    )
                await add_service_reminder_jobs(
                    scheduler,
                    service_registry.list_services(),
                    scheduled_service_reminder,
                    tz,
                    debug_logger,
                    registry=service_registry,
                )

            context.refresh_service_reminder_jobs = refresh_service_reminders

            async def scheduled_group_message_expiry() -> None:
                try:
                    await _expire_group_reminder_messages(
                        bot,
                        service_registry,
                        credentials.admin_tg_id,
                        datetime.now(tz),
                        debug_logger,
                    )
                except Exception:
                    debug_logger.exception(
                        "Ошибка очистки групповых сообщений напоминаний"
                    )
                    await _notify_admin(
                        bot,
                        credentials.admin_tg_id,
                        "Не удалось выполнить очистку старых групповых "
                        "напоминаний. Подробности записаны в журнал.",
                        debug_logger,
                    )

            scheduler.add_job(
                scheduled_group_message_expiry,
                "cron",
                minute="*",
                id="reminder-message-expiry",
                replace_existing=True,
                misfire_grace_time=None,
                coalesce=True,
                max_instances=1,
            )

            async def retry_range_reports() -> None:
                task = asyncio.current_task()
                if task is not None:
                    active_jobs.add(task)
                try:
                    pending = service_registry.list_pending_range_reports()
                    for service_id, source_sunday in pending:
                        await _send_range_report(
                            bot, service_registry, service_id, source_sunday,
                            credentials.admin_tg_id, debug_logger,
                        )
                finally:
                    if task is not None:
                        active_jobs.discard(task)

            scheduler.add_job(
                retry_range_reports, "cron", minute="*/10",
                id="range-report-retry", replace_existing=True,
                coalesce=True, max_instances=1,
            )

            async def scheduled_user_reminder(schedule_id: int) -> None:
                schedule = service_registry.get_user_reminder_schedule(
                    schedule_id
                )
                if schedule is None:
                    return
                run_date = scheduled_reminder_date(
                    datetime.now(tz), schedule["reminder_time"]
                )
                event_date = run_date + timedelta(
                    days=schedule["reminder_days"]
                )
                accounts = personal_accounts(service_registry, schedule["actor_id"])
                if not accounts:
                    return
                # The same recipient can be re-bound while Telegram is
                # accepting a message. Keep the existing lock across IDs.
                lock = user_reminder_locks.setdefault((accounts[-1], event_date), asyncio.Lock())
                task = asyncio.current_task()
                if task is not None:
                    active_jobs.add(task)
                try:
                    async with lock:
                        await _process_user_reminder_schedule(
                            bot,
                            credentials,
                            shm_dir,
                            tz,
                            service_registry,
                            schedule_id,
                            interaction_logger,
                            debug_logger,
                            run_date=run_date,
                            state_cache=state_cache,
                            backup_manager=backup_manager,
                        )
                except Exception:
                    debug_logger.exception(
                        "Ошибка обработки личного расписания %s",
                        schedule_id,
                    )
                    await _notify_admin(
                        bot,
                        credentials.admin_tg_id,
                        "Ошибка обработки личного напоминания. "
                        "Подробности записаны в журнал.",
                        debug_logger,
                    )
                finally:
                    if task is not None:
                        active_jobs.discard(task)

            async def refresh_user_reminder_jobs(
                actor_id: int | None = None,
            ) -> None:
                if service_registry is None or scheduler is None:
                    return
                await refresh_user_reminder_schedule_jobs(
                    scheduler,
                    service_registry,
                    scheduled_user_reminder,
                    tz,
                    debug_logger,
                    actor_id=actor_id,
                )

            context.refresh_user_reminder_jobs = refresh_user_reminder_jobs

            previous_registry_callback = service_registry.on_change

            def schedule_user_job_refresh() -> None:
                if previous_registry_callback is not None:
                    previous_registry_callback()
                if shutdown_started or scheduler is None or not scheduler.running:
                    return
                refresh_task = asyncio.create_task(
                    refresh_user_reminder_jobs(),
                    name="reminder-bot-refresh-user-reminder-jobs",
                )
                active_jobs.add(refresh_task)
                refresh_task.add_done_callback(active_jobs.discard)

            service_registry.on_change = schedule_user_job_refresh

            async def scheduled_replacement_close(poll_id: str) -> None:
                task = asyncio.current_task()
                if task is not None:
                    active_jobs.add(task)
                try:
                    await context.close_replacement_poll(poll_id)
                except Exception:
                    debug_logger.exception(
                        "Ошибка подведения итога опроса замены %s", poll_id
                    )
                finally:
                    if task is not None:
                        active_jobs.discard(task)

            def schedule_replacement_close(poll_id: str, deadline) -> None:
                """Итог опроса замены по сроку (этап 3.3)."""
                if scheduler is None:
                    return
                scheduler.add_job(
                    scheduled_replacement_close,
                    "date",
                    run_date=max(deadline, datetime.now(tz)),
                    args=[poll_id],
                    id=f"replacement-poll-{poll_id}",
                    replace_existing=True,
                    misfire_grace_time=None,
                )

            def cancel_replacement_close(poll_id: str) -> None:
                if scheduler is None:
                    return
                try:
                    scheduler.remove_job(f"replacement-poll-{poll_id}")
                except JobLookupError:
                    pass

            context.schedule_replacement_close = schedule_replacement_close
            context.cancel_replacement_close = cancel_replacement_close

            async def render_saved_reminder(reminder_id, occurrence, *, saved_weeks=None):
                return await get_group_reminder_preview(
                    reminder_id, credentials, shm_dir, tz, service_registry, debug_logger,
                    saved_occurrence=occurrence, saved_weeks=saved_weeks, backup_manager=backup_manager,
                )

            async def retry_replacement_notices():
                from .replacement import deliver_replacement_notices
                task = asyncio.current_task()
                active_jobs.add(task)
                try:
                    await deliver_replacement_notices(bot, service_registry, debug_logger)
                    await reminder_edits.refresh(
                        bot, service_registry, render_saved_reminder, datetime.now(tz).date(), debug_logger,
                    )
                except Exception:
                    debug_logger.exception("Не удалось повторить оповещения о заменах")
                finally:
                    active_jobs.discard(task)

            scheduler.add_job(retry_replacement_notices, "interval", seconds=30,
                              id="replacement-notices", max_instances=1, coalesce=True)

            async def retry_poll_stops():
                from .replacement import retry_replacement_poll_stops
                task = asyncio.current_task()
                active_jobs.add(task)
                try:
                    await retry_replacement_poll_stops(bot, service_registry, debug_logger)
                except Exception:
                    debug_logger.exception("Не удалось повторить остановку опросов замены")
                finally:
                    active_jobs.discard(task)

            scheduler.add_job(retry_poll_stops, "interval", seconds=30,
                              id="replacement-poll-stops", max_instances=1, coalesce=True)

        try:
            _write_pid(pid_file)
            pid_created = True
        except FileExistsError as exc:
            existing_process = _existing_pid_process_status(pid_file)
            if existing_process is None:
                status = "Содержимое PID-файла не удалось безопасно проверить."
            elif existing_process[1]:
                status = f"Процесс с PID {existing_process[0]} уже запущен."
            else:
                status = (
                    f"PID-файл устарел (PID {existing_process[0]} "
                    "не соответствует живому процессу)."
                )
            message = (
                f"PID-файл уже существует: {pid_file}. {status} "
                "Удалите его вручную, если он устарел."
            )
            debug_logger.error(message)
            raise FileExistsError(message) from exc

        if service_registry is not None:
            await _recover_reminder_journal(service_registry, debug_logger)

        # Меню команд обновляется в фоне: после перезагрузки сервера DNS
        # бывает недоступен минутами, а manage.sh ждёт PID-файл лишь 30 с.
        if callable(getattr(bot, "set_my_commands", None)):
            async def sync_commands_in_background() -> None:
                retries = _retry_delays()
                while True:
                    try:
                        if await sync_admin_commands(
                            bot, service_registry, credentials.admin_tg_id, debug_logger
                        ):
                            return
                    except Exception:
                        debug_logger.exception("Не удалось обновить меню команд")
                        return
                    await anext(retries)

            commands_task = asyncio.create_task(
                sync_commands_in_background(),
                name="reminder-bot-sync-commands",
            )
        if service_registry is not None:
            await refresh_service_reminders()
            # Ночью выключаются напоминания с завершённым периодом (этап 4.2).
            scheduler.add_job(
                refresh_service_reminders,
                "cron",
                hour=0,
                minute=5,
                id="reminder-period-expiry",
                replace_existing=True,
                misfire_grace_time=None,
                coalesce=True,
            )

            event_note_alerts: dict[tuple[str, str, str], datetime] = {}

            async def event_note_tick() -> None:
                now = datetime.now(tz)

                async def notify_note_failure(sunday: str, service_id: str, reason: str) -> bool:
                    key = (sunday, service_id, reason)
                    if key in event_note_alerts and now - event_note_alerts[key] < timedelta(hours=1):
                        return False
                    debug_logger.warning(
                        "Общая заметка на %s не доставлена служению %s: %s",
                        sunday, service_id, reason,
                    )
                    sent = await _notify_admin(
                        bot, credentials.admin_tg_id,
                        f"Общая заметка на {sunday} не доставлена служению "
                        f"«{service_id}»: {reason}. Проверьте настройки и журнал.",
                        debug_logger,
                    )
                    if sent:
                        event_note_alerts[key] = now
                    return sent

                try:
                    await send_scheduled_event_notes(
                        bot, service_registry, now, debug_logger, notify_note_failure,
                    )
                except (sqlite3.Error, OSError, ValueError):
                    debug_logger.exception("Не удалось обработать рассылку общих заметок")
                    await notify_note_failure(
                        "неизвестную дату", "рассылка", "ошибка обработки",
                    )

            scheduler.add_job(
                event_note_tick, "cron", minute="*", id="event-note-delivery",
                replace_existing=True, coalesce=True, max_instances=1,
            )

            month_summary_pause: dict[str, datetime] = {}
            # Утверждение, назначения и пометки перечитываются из БД
            # для каждого получателя, без сетевого обновления.
            waiting_events: dict[str, Any] = {}

            async def month_summary_events(
                *, fresh: bool = False, **kwargs
            ) -> list:
                return await _load_month_summary_events(
                    context.load_upcoming_service_events,
                    service_registry, waiting_events, datetime.now(tz),
                    fresh=fresh, **kwargs,
                    public_url=credentials.yandex_public_url,
                )

            async def month_summary_tick() -> None:
                """Сводка на месяц (этап 4.1): раз в минуту — кому пора.

                После сбоя загрузки графика — пауза 10 минут."""
                now = datetime.now(tz)
                resume_at = month_summary_pause.get("until")
                if resume_at is not None and now < resume_at:
                    return
                month_summary_pause.clear()
                try:
                    run = await send_due_month_summaries(
                        bot, service_registry, month_summary_events, now,
                        debug_logger,
                    )
                except Exception as exc:
                    waiting_events.clear()
                    month_summary_pause["until"] = now + timedelta(minutes=10)
                    debug_logger.warning(
                        "Сводка на месяц отложена на 10 минут: %s: %s",
                        type(exc).__name__, exc, exc_info=True,
                    )
                    return
                if not run.waiting:
                    # Никто не ждёт — следующий раз график читается свежим.
                    forced_at = waiting_events.get("forced_at")
                    waiting_events.clear()
                    if forced_at is not None:
                        waiting_events["forced_at"] = forced_at
                if run.sent:
                    interaction_logger.info(
                        "Сводок на месяц отправлено: %s", run.sent
                    )

            scheduler.add_job(
                month_summary_tick,
                "cron",
                minute="*",
                id="month-summary",
                replace_existing=True,
                misfire_grace_time=None,
                coalesce=True,
                max_instances=1,
            )

            async def readiness_tick() -> None:
                """Опрос готовности (этап 5): превью, запуск, напоминание,
                срок — раз в минуту; после перезапуска досылается."""
                try:
                    await run_readiness_tick(
                        bot, service_registry, datetime.now(tz), tz,
                        credentials.admin_tg_id, debug_logger,
                        TELEGRAM_TEXT_LIMIT,
                        # Прошлый месяц для интервалов предложенного графика.
                        events_loader=context.load_upcoming_service_events,
                    )
                except Exception:
                    debug_logger.exception("Сбой проверки опроса готовности")

            scheduler.add_job(
                readiness_tick,
                "cron",
                minute="*",
                id="readiness",
                replace_existing=True,
                misfire_grace_time=None,
                coalesce=True,
                max_instances=1,
            )
            await refresh_user_reminder_jobs()
            # Открытые опросы замены переживают перезапуск бота.
            _reschedule_open_polls(
                service_registry, schedule_replacement_close, debug_logger
            )
        if service_registry is not None and getattr(credentials, "max_bot_token", None):
            from .max_api import MaxAPIError, max_runtime

            try:
                max_client = await max_resources.enter_async_context(
                    max_runtime(service_registry, credentials, debug_logger),
                )
            except (MaxAPIError, OSError) as exc:
                debug_logger.error("Не удалось запустить интеграцию MAX: %s", exc)
            else:
                service_registry.max_client = max_client

                async def retry_max_messages() -> None:
                    while True:
                        try:
                            await max_client.deliver(service_registry, debug_logger)
                        except Exception:
                            debug_logger.exception("Не удалось обработать очередь MAX")
                        await asyncio.sleep(10)

                async def retry_max_reminders() -> None:
                    active: dict[int, asyncio.Task] = {}
                    slots = asyncio.Semaphore(4)
                    try:
                        while True:
                            try:
                                await _retry_max_group_reminders(
                                    service_registry, scheduled_service_reminder,
                                    active=active, slots=slots,
                                )
                            except Exception:
                                debug_logger.exception("Не удалось повторить групповые напоминания MAX")
                            await asyncio.sleep(10)
                    finally:
                        for task in active.values():
                            task.cancel()
                        await asyncio.gather(*active.values(), return_exceptions=True)

                max_delivery_task = asyncio.create_task(
                    retry_max_messages(), name="reminder-bot-max-delivery",
                )
                max_reminder_retry_task = asyncio.create_task(
                    retry_max_reminders(), name="reminder-bot-max-reminder-retry",
                )
        scheduler.start()
        if backup_manager is not None:
            schedule_refresh_task = asyncio.create_task(
                backup_manager.run_schedule_refresh(download_backup_schedule),
                name="reminder-bot-schedule-refresh",
            )
            storage_check_task = asyncio.create_task(
                backup_manager.run_storage_checks(),
                name="reminder-bot-storage-check",
            )
            nightly_backup_task = asyncio.create_task(
                backup_manager.run_nightly(),
                name="reminder-bot-nightly-backup",
            )
        if not await _wait_for_telegram(bot, debug_logger):
            debug_logger.info("Остановка до подключения к Telegram")
            return
        await _configure_webapp_menu(bot, PROJECT_DIR, debug_logger)
        from .report_server import bot_web
        context.team_enabled = team_enabled
        if service_registry is not None:
            service_registry.web_context = context
        async with bot_web(service_registry, bot, credentials, tz, team_enabled=context.team_enabled) as report_url:
            context.report_url = report_url
            await dp.start_polling(bot, close_bot_session=False)
    finally:
        # Bound work/cancellation to 20/30 seconds. Resource closure follows;
        # backup close may still outlive manage.sh's external 35-second limit.
        shutdown_deadline = asyncio.get_running_loop().time() + 20
        shutdown_started = True
        scheduler_paused = False
        background_tasks = [task for task in (
            nightly_backup_task, schedule_refresh_task, storage_check_task, commands_task,
            max_delivery_task, max_reminder_retry_task,
        ) if task is not None]
        try:
            if scheduler is not None and scheduler.running:
                try:
                    scheduler.pause()
                    scheduler_paused = True
                except Exception:
                    debug_logger.exception("Не удалось приостановить планировщик перед остановкой обработчиков")
            await _drain_shutdown_work(dp, background_tasks, active_jobs, debug_logger, deadline=shutdown_deadline)
        finally:
            try:
                if scheduler is not None and scheduler.running:
                    if not scheduler_paused:
                        scheduler.pause()
                    scheduler.shutdown(wait=False)
            finally:
                try:
                    await max_resources.aclose()
                    if backup_manager is not None:
                        await backup_manager.close()
                finally:
                    try:
                        if bot is not None:
                            await bot.session.close()
                    finally:
                        if pid_created:
                            _remove_pid_if_owned(pid_file)


async def run(args: CliArgs) -> None:
    with application_instance_lock(Path(args.shm_dir)):
        await _run_locked(args)


__all__ = ["run"]

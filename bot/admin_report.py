"""Отчёт администраторам служения о напоминании (этап 3.2).

Отчёт уходит в личные чаты админов служения после группового напоминания
и редактируется, когда участники отвечают «Принял» / «Не смогу». Для
обычных графиков отчёт один на дату, для диапазонного — на неделю.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from types import SimpleNamespace
from weakref import WeakValueDictionary

from aiogram.types import LinkPreviewOptions

from .presentation import (
    display_name,
    apply_replacements,
    format_task_assignments,
    ordered_task_assignments,
    task_assignment_names,
    task_is_informational,
)
from .service_registry import DEFAULT_ADMIN_REPORT_TEMPLATE
from .ui import render_edit_screen, render_screen_chunks, send_telegram_screen

# Ошибки Telegram, после которых отчёт нужно отправить заново.
_GONE_MESSAGE_ERRORS = (
    "message to edit not found",
    "message can't be edited",
    "message_id_invalid",
)
_TRUNCATED_NOTE = "… отчёт сокращён: не помещается в одно сообщение"

_CONFIRMATION_LABELS = {
    "confirmed": "✅ подтвердил(а)",
    "declined": "🚫 не сможет",
}
_REPORT_LOCKS: WeakValueDictionary[tuple, asyncio.Lock] = WeakValueDictionary()
_REPORT_SENDS: dict[tuple, asyncio.Task] = {}
# Retain acknowledged sends across retries, even if the registry is reopened.
_UNSAVED_REPORTS: dict[tuple, dict[int, dict]] = {}
_REPORT_OPERATION_TIMEOUT = 10


def pending_report_sends() -> set[asyncio.Task]:
    """Include sends that outlived their callers in the shared shutdown budget."""
    return set(_REPORT_SENDS.values())


def _save_acknowledged_report(registry, key: tuple, admin_id: int) -> None:
    pending = _UNSAVED_REPORTS[key]
    registry.save_admin_report(key[1], key[2], admin_id, **pending[admin_id])
    del pending[admin_id]
    if not pending:
        del _UNSAVED_REPORTS[key]


def _report_snapshot(report: dict) -> tuple:
    return (report["assignments"], report.get("source_sunday"), bool(report.get("shared_ordinary")),
            report["approved_ordinary"])


def _is_range_assignments(assignments: dict) -> bool:
    return bool(assignments) and all(
        isinstance(day, str) and len(day) == 10 and day[4] == "-"
        and day[7] == "-" and isinstance(day_assignments, dict)
        for day, day_assignments in assignments.items()
    )


def _report_storage_key(event_date: date, source_sunday: str | None,
                        assignments: dict | None) -> str:
    if source_sunday is not None and (not assignments or _is_range_assignments(assignments)):
        return f"{source_sunday}#range"
    return event_date.isoformat()


class _Values(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _people(assignments: dict, service_id: str | None = None) -> list[tuple[str, str]]:
    return [
        (task, name)
        for task, task_info in ordered_task_assignments(assignments, service_id)
        if not task_is_informational(task_info)
        for name in task_assignment_names(task_info)
    ]


def _status_rows(people, contacts, recipients, display_names):
    """Keep ambiguous mentions unlinked while listing each account's own status."""
    for task, name in dict.fromkeys(people):
        key = task, name
        accounts = recipients.get(key, (contacts.get(key),))
        for index, contact in enumerate(accounts, 1):
            label = (display_names or {}).get(name) or display_name(contact, name)
            if len(accounts) > 1:
                label += f" ({index})"
            yield task, label, contact.get("telegram_id") if contact else None


_SHORTENED = "… сокращено: не помещается в одно сообщение"


def build_report_text(
    template: str | None,
    service_name: str,
    event_date: date,
    assignments: dict,
    contacts_by_name: dict[tuple[str, str], dict],
    notifications_enabled: Callable[[int], bool],
    confirmations: dict[tuple[str, int], str],
    limit: int | None = None,
    *,
    display_names: dict[str, str] | None = None,
    service_id: str | None = None,
    recipients: dict[tuple[str, str], list[dict]] | None = None,
    range_entries: list[tuple[date, str, bool, dict, dict, dict, dict]] | None = None,
) -> str:
    """confirmations — {(задача, Telegram ID): status}: ответ принадлежит
    аккаунту, а не имени, поэтому перепривязка имени не переносит чужой
    ответ. С limit длинный отчёт сокращается так, чтобы ответы
    участников оставались видны: сначала сворачиваются статусы доставки,
    затем список назначений."""
    delivery = []
    answers = []
    if range_entries is None:
        entries = [(event_date, "", False, assignments, confirmations, contacts_by_name, recipients or {})]
    else:
        entries = range_entries
    task_assignment_lines = []
    for day, day_label, is_range, day_assignments, day_confirmations, day_contacts, day_recipients in entries:
        people = _people(day_assignments, service_id)
        if range_entries is not None:
            icon = "📆" if is_range else "📅"
            heading = f"{icon} {day_label}"
            task_assignment_lines.extend([
                heading,
                format_task_assignments(
                    day_assignments, day_contacts, mark_unlinked=True,
                    display_names=display_names, service_id=service_id,
                ),
            ])
            delivery.append(heading)
            answers.append(heading)
        for task, shown_name, telegram_id in _status_rows(people, day_contacts, day_recipients, display_names):
            if not telegram_id:
                delivery.append(
                    f"⚪ {shown_name} ({task}) — тг аккаунт к боту не подключен"
                )
            elif not notifications_enabled(telegram_id):
                delivery.append(
                    f"🔕 {shown_name} ({task}) — уведомления выключены"
                )
            else:
                delivery.append(
                    f"✅ {shown_name} ({task}) — уведомления включены"
                )
            status = (
                day_confirmations.get((task, telegram_id))
                if telegram_id else None
            )
            label = _CONFIRMATION_LABELS.get(status, "⏳ нет ответа")
            answers.append(f"{label} — {shown_name} ({task})")
    values = {
        "service_name": service_name,
        "sunday_date": f"{event_date:%d.%m.%Y}",
        "task_assignments": (
            "\n".join(task_assignment_lines)
            if range_entries is not None else format_task_assignments(
                assignments, contacts_by_name, mark_unlinked=True,
                display_names=display_names, service_id=service_id,
            )
        ),
        "delivery_status": "\n".join(delivery) or "⚪ нет назначений",
        "confirmation_status": "\n".join(answers) or "⚪ нет назначений",
    }
    text_template = template or DEFAULT_ADMIN_REPORT_TEMPLATE

    def render() -> str:
        return text_template.format_map(_Values(values))

    if limit is None:
        return render()
    for field in ("delivery_status", "task_assignments"):
        if _fits(render(), limit):
            break
        values[field] = _SHORTENED
    return fit_one_screen(render(), limit)


def _fits(text: str, limit: int) -> bool:
    return len(render_screen_chunks(text, limit=limit)) == 1


def fit_one_screen(text: str, limit: int) -> str:
    """Отчёт редактируется на месте, поэтому должен влезать в один экран."""
    if _fits(text, limit):
        return text
    lines = text.splitlines()

    def candidate(count: int) -> str:
        return "\n".join([*lines[:count], _TRUNCATED_NOTE])

    # Наибольшее число начальных строк, которое ещё влезает в экран.
    low, high = 0, len(lines) - 1
    while low < high:
        middle = (low + high + 1) // 2
        if _fits(candidate(middle), limit):
            low = middle
        else:
            high = middle - 1
    return candidate(low)


def report_recipients(registry, service_id: str, fallback_admin_id: int) -> list[int]:
    """Админы служения; без них — суперадмин из настроек."""
    return registry.list_service_admins(service_id) or [fallback_admin_id]


def _ordinary_sources_for_date(registry, service_id: str, event_date: date) -> list[str]:
    from .event_notes import _source_sundays_for_event
    from .schedule_plan import approved_range_window

    return [
        source for source in dict.fromkeys(
            _source_sundays_for_event(registry, service_id, event_date),
        )
        if approved_range_window(registry, service_id, date.fromisoformat(source)) is None
    ]


@dataclass(frozen=True)
class OrdinaryReportApproval:
    covered: bool
    sources: tuple[str, ...] = ()
    events: tuple = ()


def ordinary_report_approval(registry, service_id: str, event_date: date) -> OrdinaryReportApproval:
    """Include approved empty days, but never count an overlapping range week."""
    from .app import _bot_plan_events, _covered
    from .schedule_plan import approved_range_window

    sundays = {
        event_date + timedelta(days=offset)
        for offset in range(-6, 7) if (event_date.weekday() + offset) % 7 == 6
    }
    ordinary = {
        day.isoformat() for day in sundays
        if approved_range_window(registry, service_id, day) is None
    }
    events, covered = _bot_plan_events(
        registry, event_date, event_date, service_id=service_id, source_sundays=ordinary,
    )
    if not _covered(SimpleNamespace(service_id=service_id, event_date=event_date), covered):
        return OrdinaryReportApproval(False)
    return OrdinaryReportApproval(
        True, tuple(_ordinary_sources_for_date(registry, service_id, event_date)),
        tuple(event for event in events if event.event_date == event_date),
    )


def _ordinary_assignments_for_date(
    registry, service_id: str, event_date: date, sources: list[str], *,
    with_replacements: bool,
) -> dict:
    from .schedule_plan import _effective_plan_assignments

    people = registry.readiness_people(service_id)
    combined = {}
    for source in sources:
        plan = registry.get_schedule_plan(service_id, source[:7])
        if plan is None or source not in (plan.get("approved") or {}):
            continue
        tasks = _effective_plan_assignments(
            registry, plan, people, source_sunday=source, with_replacements=with_replacements,
        ).get(event_date, {})
        for task, names in tasks.items():
            item = combined.setdefault(task, {"names": [], "is_informational": False})
            item["names"] = list(dict.fromkeys([*item["names"], *names]))
    return combined


def _ordinary_report_notes(registry, service_id: str, event_date: date, assignments: dict) -> dict:
    source_key = getattr(registry, "schedule_source_key", None)
    if source_key is None:
        # Standalone callers can supply notes without a configured workbook.
        return {task: info for task, info in assignments.items() if task_is_informational(info)}
    from .app import _saved_note_events_by_key, _service_event_assignments

    return _service_event_assignments([
        event for event in _saved_note_events_by_key(registry, source_key, event_date, event_date)
        if event.service_id == service_id
    ])


def report_text(registry, service: dict, event_date: date, assignments: dict,
                admin_actor_id: int, limit: int,
                template: str | None = None, *,
                source_sunday: str | None = None, shared_ordinary: bool = False) -> str:
    """template — шаблон отчёта (черновик для предпросмотра); None —
    встроенный."""
    contacts = registry.list_responsible_contacts(admin_actor_id, service["id"])
    contacts_by_name = {
        (item["task"], item["name"]): item for item in contacts
    }

    def contacts_for_day(day):
        recipients = registry.one_off_recipients(service["id"], day)
        mentions = contacts_by_name | {
            key: accounts[0] if len(accounts) == 1 else {} for key, accounts in recipients.items()
        }
        return mentions, recipients

    recipients = {}
    range_entries = None
    if source_sunday is not None and _is_range_assignments(assignments):
        from .event_notes import validate_event_sunday

        source_day = validate_event_sunday(source_sunday)
        from .schedule_plan import approved_range_week, range_assignment_roles, range_role_accounts

        snapshot = approved_range_week(registry, service["id"], source_day)
        if snapshot is None:
            raise ValueError("Утверждённый диапазон изменился.")
        task = snapshot[1]
        roles = range_assignment_roles(registry, service["id"], source_day, snapshot)
        range_start = source_day + timedelta(days=snapshot[0][0])
        range_end = source_day + timedelta(days=snapshot[0][1])
        weekdays = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
        range_label = (
            f"{range_start:%d.%m} ({weekdays[range_start.weekday()]}) – "
            f"{range_end:%d.%m} ({weekdays[range_end.weekday()]})"
        )
        grouped: dict[tuple[date, str, bool], dict] = {}
        role_accounts = None
        for day_text, day_assignments in sorted(assignments.items()):
            actual_day = date.fromisoformat(day_text)
            day_contacts, day_recipients = contacts_for_day(actual_day)
            day_confirmations = registry.list_confirmations(service["id"], day_text)
            replacements = registry.list_replacements(
                service["id"], day_text, source_sunday=source_day.isoformat(),
            )
            for replacement in replacements:
                if replacement.get("telegram_id"):
                    day_contacts.setdefault(
                        (replacement["task"], replacement["new_name"]),
                        {
                            "name": replacement["new_name"],
                            "telegram_id": replacement["telegram_id"],
                            "username": replacement.get("username") or "",
                        },
                    )
            for task_name, task_info in day_assignments.items():
                for name in task_assignment_names(task_info):
                    person_roles = (
                        roles.get((actual_day, name), (False,))
                        if task_name == task else (False,)
                    )
                    for is_fixed in person_roles:
                        is_period = not is_fixed and range_start != range_end
                        label = (
                            range_label if is_period else
                            f"{actual_day:%d.%m} ({weekdays[actual_day.weekday()]})"
                        )
                        key = (actual_day, label, is_period)
                        entry = grouped.setdefault(
                            key, {"assignments": {}, "confirmations": day_confirmations,
                                  "contacts": day_contacts, "recipients": {}},
                        )
                        item = entry["assignments"].setdefault(
                            task_name, {"names": [], "is_informational": False},
                        )
                        if name not in item["names"]:
                            item["names"].append(name)
                        accounts = day_recipients.get((task_name, name))
                        if accounts and len(accounts) > 1 and task_name == task:
                            if role_accounts is None:
                                role_accounts = range_role_accounts(registry, service["id"], source_day, task)
                            # The same calendar date can belong to adjacent
                            # weeks or to both a fixed day and a flexible slot.
                            roles_here = person_roles if range_start == range_end else (is_fixed,)
                            ids = {account for role in roles_here
                                   for account in role_accounts.get((actual_day, role, name), ())}
                            accounts = [person for person in accounts if person.get("telegram_id") in ids]
                        if accounts is not None:
                            entry["recipients"][task_name, name] = accounts
        range_entries = [
            (
                day, label, is_range, value["assignments"],
                value["confirmations"], value["contacts"], value["recipients"],
            )
            for (day, label, is_range), value in sorted(
                grouped.items(), key=lambda item: (item[0][0], item[0][2]),
            )
        ]
        assignments = {}
        confirmations = {}
    else:
        contacts_by_name, recipients = contacts_for_day(event_date)
        if not shared_ordinary:
            assignments = apply_replacements(
                assignments,
                registry.list_replacements(
                    service["id"], event_date.isoformat(),
                    **({"source_sunday": source_sunday}
                       if source_sunday is not None else {}),
                ),
            )
        confirmations = registry.list_confirmations(
            service["id"], event_date.isoformat(),
        )
    return build_report_text(
        template,
        service["name"],
        event_date,
        assignments,
        contacts_by_name,
        lambda telegram_id: registry.is_user_notifications_enabled(
            telegram_id, service["id"]
        ),
        confirmations,
        limit=limit, display_names=registry.service_display_names(service["id"]),
        service_id=service["id"],
        recipients=recipients, range_entries=range_entries,
    )


async def send_admin_reports(
    bot,
    registry,
    service: dict,
    event_date: date,
    assignments: dict | None,
    admin_actor_id: int,
    logger: logging.Logger,
    limit: int,
    *,
    source_sunday: str | None = None,
    shared_ordinary: bool = False,
    queued_replacement: dict | None = None,
    prepared_approval: OrdinaryReportApproval | None = None,
) -> bool:
    """Отчёт текущим админам служения: отправленный за дату или неделю
    редактируется, недоставленный или удалённый — отправляется заново.
    Снятые с служения админы обновлений больше не получают.
    assignments=None обновляет сохранённый отчёт за дату либо, если
    указано source_sunday, за неделю."""
    if source_sunday is not None:
        from .event_notes import validate_event_sunday

        source_sunday = validate_event_sunday(source_sunday).isoformat()
    event_iso = _report_storage_key(event_date, source_sunday, assignments)
    if assignments is not None and event_iso == event_date.isoformat() and prepared_approval is None:
        prepared_approval = ordinary_report_approval(registry, service["id"], event_date)
    key = str(registry.path.resolve()), service["id"], event_iso
    lock = _REPORT_LOCKS.setdefault(key, asyncio.Lock())
    if queued_replacement is not None:
        await asyncio.wait_for(lock.acquire(), timeout=_REPORT_OPERATION_TIMEOUT)
    else:
        await lock.acquire()
    try:
        # A previous queued send can still replace the stored message ID.
        # Defer both direct and queued refreshes until the snapshot is stable.
        if any(report_key == key for report_key, _ in _REPORT_SENDS):
            return False
        # Never try editing the old ID while its replacement is still unsaved.
        for admin_id in tuple(_UNSAVED_REPORTS.get(key, {})):
            try:
                _save_acknowledged_report(registry, key, admin_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Не удалось сохранить отправленный отчёт админу %s по служению %s: %s",
                    admin_id, service["id"], type(exc).__name__,
                )
                return False
        return await _send_admin_reports_locked(
            bot, registry, service, event_date, assignments, admin_actor_id,
            logger, limit, key, source_sunday, shared_ordinary, queued_replacement,
            prepared_approval,
        )
    finally:
        lock.release()


async def _send_admin_reports_locked(
    bot, registry, service: dict, event_date: date, assignments: dict | None,
    admin_actor_id: int, logger: logging.Logger, limit: int,
    report_key: tuple, source_sunday: str | None,
    shared_ordinary: bool, queued_replacement: dict | None,
    prepared_approval: OrdinaryReportApproval | None,
) -> bool:
    event_iso = report_key[2]
    stored = {
        report["admin_id"]: report
        for report in registry.list_admin_reports(
            service["id"], event_iso, include_updated_at=True, include_provenance=True,
        )
    }
    if assignments is None and not stored:
        return True

    def delete_reports(admin_ids):
        for admin_id in admin_ids:
            registry.delete_admin_report(service["id"], event_iso, admin_id)

    refresh_date = assignments is None and source_sunday is None
    # Check after both the weekly Telegram edit and the date lock wait. A
    # source filter may be absent on an approved report or present on Excel.
    current_approval = (
        ordinary_report_approval(registry, service["id"], event_date)
        if event_iso == event_date.isoformat() else OrdinaryReportApproval(False)
    )
    approved_ordinary = current_approval.covered
    retired = set()
    if refresh_date and not approved_ordinary:
        # A partial edit can leave a mix of ordinary and Excel messages.
        # Choose the latest snapshot only among the surviving Excel rows.
        retired = {
            admin_id for admin_id, row in stored.items()
            if row["approved_ordinary"] or row.get("shared_ordinary")
        }
        for admin_id in retired:
            del stored[admin_id]
        if not stored:
            delete_reports(retired)
            return True
    latest = max(stored.values(), key=lambda row: row["updated_at"], default=None)
    # Legacy rows can predate monotonic timestamps. Never break a conflicting
    # tie by admin ID when there is no approved snapshot to rebuild from.
    ambiguous = any(
        row["updated_at"] == latest["updated_at"] and _report_snapshot(row) != _report_snapshot(latest)
        for row in stored.values()
    )
    if refresh_date:
        if ambiguous and not approved_ordinary:
            logger.warning("Не удалось определить актуальный отчёт служения %s за %s", service["id"], event_iso)
            return False
        # A scheduled delivery may have updated or retired the report while
        # this refresh waited for the lock. Never replay a pre-lock snapshot.
        assignments = latest["assignments"]
        source_sunday = None if ambiguous else latest.get("source_sunday")
    elif assignments is None:
        from .schedule_plan import approved_range_week, approved_range_window

        snapshot = approved_range_week(registry, service["id"], event_date)
        if snapshot is None:
            # Reapproval can keep the Sunday but turn it into an ordinary week.
            # Retire only if the approved window itself is gone.
            if approved_range_window(registry, service["id"], event_date) is None:
                delete_reports(stored)
                return True
            logger.warning(
                "Не удалось обновить отчёт служения %s за неделю %s: "
                "утверждённый диапазон больше не найден",
                service["id"], source_sunday,
            )
            return False
        assignments = {
            event_day.isoformat(): {
                task: {"names": names, "is_informational": False}
                for task, names in tasks.items() if names
            }
            for event_day, tasks in snapshot[2].items() if tasks
        }
    shared_ordinary = event_iso == event_date.isoformat() and (
        shared_ordinary or bool(approved_ordinary and latest and not ambiguous and latest.get("shared_ordinary"))
    )
    if prepared_approval and prepared_approval.covered and not approved_ordinary:
        # A cancelled scheduled delivery is not an Excel fallback. Leave any
        # existing legacy message alone until a refresh of that report.
        logger.info("Утверждение графика %s на %s отменено до отправки отчёта", service["id"], event_iso)
        return False
    rebuild = approved_ordinary and (refresh_date or prepared_approval != current_approval)
    if rebuild or shared_ordinary:
        sources = list(current_approval.sources)
        if shared_ordinary:
            source_sunday = None
        elif source_sunday in sources:
            sources = [source_sunday]
        else:
            # Reapproval can move the same date to a different Sunday.
            source_sunday = sources[0] if len(sources) == 1 else None
            shared_ordinary = len(sources) > 1
        notes = _ordinary_report_notes(registry, service["id"], event_date, assignments)
        assignments = _ordinary_assignments_for_date(
            registry, service["id"], event_date, sources,
            with_replacements=shared_ordinary,  # report_text applies ordinary replacements once.
        )
        if not assignments:
            source_sunday = None  # An empty ordinary report is not a range report.
        assignments = {**notes, **assignments}
    if not refresh_date and not rebuild and latest and (
        latest.get("source_sunday") != source_sunday
        and not (
            event_iso == event_date.isoformat()
            and (source_sunday is None or latest.get("source_sunday") is None)
        )
    ):
        raise ValueError(
            "На эту дату уже есть отчёт другой недели; проверьте график."
        )
    text = report_text(
        registry, service, event_date, assignments, admin_actor_id, limit,
        service.get("admin_report_template"), source_sunday=source_sunday,
        shared_ordinary=shared_ordinary,
    )

    def current_recipients():
        admins = registry.list_service_admins(service["id"])
        return admins or ([admin_actor_id] if registry.is_super_admin(admin_actor_id) else [])

    async def checked_request(target, operation, *args, **kwargs):
        if target not in current_recipients():
            raise PermissionError("Получатель отчёта изменился")
        return await operation(*args, **kwargs)

    def checked_send(target, body, **kwargs):
        return checked_request(target, bot.send_message, target, body, **kwargs)

    async def send_and_save(target):
        try:
            sent = await send_telegram_screen(checked_send, target, text, limit=limit)
            message_id = getattr(sent, "message_id", None)
            if message_id is None:
                return False
            _UNSAVED_REPORTS.setdefault(report_key, {})[target] = {
                "message_id": message_id, "assignments": assignments,
                "source_sunday": source_sunday, "shared_ordinary": shared_ordinary,
                "approved_ordinary": approved_ordinary,
            }
            _save_acknowledged_report(registry, report_key, target)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Не удалось отправить или сохранить отчёт админу %s по служению %s: %s",
                target, service["id"], type(exc).__name__,
            )
            return False

    async def send_report(target):
        if queued_replacement is None:
            return await send_and_save(target)
        # Telegram may already have accepted the send. Bound the caller's
        # wait, but let the response reach SQLite even after timeout/cancel.
        key = report_key, target
        task = asyncio.create_task(send_and_save(target))
        _REPORT_SENDS[key] = task
        task.add_done_callback(lambda _: _REPORT_SENDS.pop(key, None))
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=_REPORT_OPERATION_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning("Ожидается ответ Telegram об отправке отчёта админу %s", target)
            return False

    recipients = current_recipients()
    if not recipients:
        return False
    complete = True
    delivered = False
    snapshot = assignments, source_sunday, shared_ordinary, approved_ordinary
    # On a partial A -> B -> A delivery the only successful recipient may
    # still have A. Record that success so the newer B cannot win on retry.
    changed = ambiguous or (latest is not None and _report_snapshot(latest) != snapshot)
    for admin_id in recipients:
        if admin_id in retired:
            continue
        report = stored.get(admin_id)
        if report is not None:
            try:
                edit = checked_request(
                    admin_id, bot.edit_message_text,
                    render_edit_screen(text, limit=limit),
                    chat_id=admin_id,
                    message_id=report["message_id"],
                    parse_mode="HTML",
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
                if queued_replacement is None:
                    await edit
                else:
                    await asyncio.wait_for(edit, timeout=_REPORT_OPERATION_TIMEOUT)
            except Exception as exc:  # noqa: BLE001
                error = str(exc).lower()
                if any(mark in error for mark in _GONE_MESSAGE_ERRORS):
                    # Сообщение удалено или его нельзя изменить — новое.
                    report = None
                    logger.info(
                        "Отчёт админу %s по служению %s не обновлён (%s); "
                        "отправляется заново",
                        admin_id, service["id"], type(exc).__name__,
                    )
                elif "message is not modified" not in error:
                    # Временный сбой: без дубля, обновится в следующий раз.
                    logger.warning(
                        "Не удалось обновить отчёт админу %s по служению "
                        "%s: %s", admin_id, service["id"], type(exc).__name__,
                    )
                    complete = False
                    continue
            if report is not None:
                if changed or _report_snapshot(report) != snapshot:
                    registry.save_admin_report(
                        service["id"], event_iso, admin_id,
                        report["message_id"], assignments,
                        source_sunday=source_sunday,
                        shared_ordinary=shared_ordinary,
                        approved_ordinary=approved_ordinary,
                    )
                delivered = True
                continue
        if await send_report(admin_id):
            delivered = True
        else:
            complete = False
    if current_recipients() != recipients:
        return False
    # A removed admin's older snapshot must not override a successful update
    # on retry. Keep it only until a current recipient has a saved report.
    if delivered:
        delete_reports(set(stored) - set(recipients))
    if complete:
        # Until the Excel edit succeeds, a retry must still distinguish
        # retired recipients from new admins awaiting their first report.
        delete_reports(retired)
    return complete


async def refresh_admin_reports(
    bot,
    registry,
    service_id: str,
    event_date: date,
    admin_actor_id: int,
    logger: logging.Logger,
    limit: int,
    *,
    task: str | None = None,
    queued_replacement: dict | None = None,
) -> bool:
    """Перестраивает отчёты после ответа участника (если отчёт на эту дату
    уже отправлялся — до группового напоминания отчёта нет)."""
    service = registry.get_service(service_id)
    if service is None:
        return True
    complete = True
    if task is not None:
        from .event_notes import _source_sundays_for_event

        sources = _source_sundays_for_event(registry, service_id, event_date, task)
        # Reapproval can move the task off the queued date. Its original
        # week may still have a report that needs the new date and names.
        queued_source = (queued_replacement or {}).get("source_sunday")
        candidates = dict.fromkeys(sources)
        if queued_source:
            candidates[queued_source] = None
        for source_sunday in candidates:
            # The first weekly send may still be awaiting Telegram with no
            # saved row yet. Check existence only once we hold its lock.
            refreshed = await send_admin_reports(
                bot, registry, service, date.fromisoformat(source_sunday),
                None, admin_actor_id, logger, limit,
                source_sunday=source_sunday,
                queued_replacement=queued_replacement,
            )
            complete = refreshed and complete
    refreshed = await send_admin_reports(
        bot, registry, service, event_date, None,
        admin_actor_id, logger, limit,
        queued_replacement=queued_replacement,
    )

    return refreshed and complete


async def notify_admins_declined(
    bot,
    registry,
    service: dict,
    event_date: date,
    task: str,
    name: str,
    admin_actor_id: int,
    logger: logging.Logger,
) -> int:
    """Сообщает админам служения об ответе «Не смогу»; возвращает число
    доставленных сообщений."""
    text = (
        f"🚫 {name} не сможет участвовать: «{task}» · {service['name']} · "
        f"{event_date:%d.%m.%Y}"
    )
    delivered = 0
    for admin_id in report_recipients(registry, service["id"], admin_actor_id):
        try:
            await bot.send_message(admin_id, text, parse_mode=None)
            delivered += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Не удалось сообщить админу %s об отказе по служению %s: %s",
                admin_id, service["id"], type(exc).__name__,
            )
    return delivered

"""One durable result per destination, including individual forum topics."""
import asyncio
import hashlib
import os
import time
from datetime import datetime
from pathlib import Path

import aiohttp
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramMigrateToChat, TelegramRetryAfter,
)
from aiogram.types import BufferedInputFile

from . import recipient
from .options import STANDARD, caption, route_mode
from .weekly import Disk, MOSCOW


async def check_route(bot, row, actor, c):
    label = await recipient.resolve(bot, row["cid"], actor, document=bool(route_mode(c, row)), topic=row["topic"])
    if not row["topic"]:
        return label
    return label + " · " + (row.get("name") or f'Тема группы № {row["topic"]}')


def disk_available():
    directory = os.getenv("CREDENTIALS_DIRECTORY")
    if not directory:
        return False
    try:
        path = Path(directory) / "yandex"
        return path.is_file() and path.stat().st_size > 0 and os.access(path, os.R_OK)
    except OSError:
        return False


async def resolve_target(disk, release, folder, path):
    parent, filename = path.rsplit("/", 1)
    if folder == STANDARD:
        target = await disk.destination(release, True, "Служение")
        parent = target.rsplit("/", 1)[0]
    else:
        current = ""
        for part in parent.split("/")[1:]:
            current += "/" + part
            info = await disk.api(current)
            if info is None:
                await disk.api(current, method="PUT")
            elif info.get("type") != "dir":
                raise ValueError("Ожидалась папка")
    return parent + "/" + filename


def owners_of(state, target):
    """Match the actual destination, including historical date directory spellings."""
    identity = target.casefold()
    return [(day, slot, key) for day, slot in state["deliveries"].items()
            for key, actual in slot.get("targets", {}).items() if actual.casefold() == identity]


def scheduled(state, release):
    slots = state.setdefault("deliveries", {})
    slot = slots.setdefault(release.start.isoformat(), {})
    for old in sorted(slots)[:-12]:
        del slots[old]
    return slot


def reopen_rejected(slot):
    """An explicit approval can retry a rejection, never a successful or uncertain send."""
    for key in list(slot):
        if slot[key] == "rejected":
            del slot[key]


async def deliver(publisher, state, prepared, actor, *, approved=True, manual=None):
    start = prepared[0].start.isoformat()
    publisher.active_delivery = [start, manual is not None, None]
    try:
        await _deliver(publisher, state, prepared, actor, approved=approved, manual=manual)
    finally:
        publisher.active_delivery = None


async def _deliver(publisher, state, prepared, actor, *, approved, manual):
    release, paths, images, version, period = prepared
    c = state["config"]
    scheduled_slot = scheduled(state, release)
    direct = manual is not None
    results = manual["results"] if direct else scheduled_slot
    skip = direct and manual["skip"]
    only = manual.get("retry_keys") if direct else None
    author = actor if direct else None

    def record(key, value, message, *, event=None):
        results[key] = value
        ledger = state.setdefault("receipts", {})
        for old in set(ledger) - state["deliveries"].keys():
            del ledger[old]
        entry = ledger.setdefault(release.start.isoformat(), {})
        receipt = manual if direct else entry
        stamp = datetime.now(MOSCOW).strftime("%H:%M:%S")
        targets = [receipt]
        overdue = direct and manual.get("before_due") is False and not c["paused"] and c["freq"] != 2
        recovered = only is not None and scheduled_slot.get(key) in ("failed", "rejected")
        promote_chat = value == "sent" and (skip or overdue or recovered)
        promote_file = key.startswith("disk:") and event and (skip or recovered)
        if promote_chat or promote_file:
            scheduled_slot[key] = value
            targets.append(entry)
        if direct and not skip and (value == "sent" or event):
            # Keep the latest confirmed manual result even if the global manual job
            # is replaced. This is separate from fulfilment of the scheduled slot.
            entry.setdefault("manual_success", {})[key] = dict(
                version=version, time=stamp, revision=state["revision"] + 1,
                before_due=manual.get("before_due", False),
                verified=event == "Проверено без повторной загрузки")
        for target in targets:
            target.setdefault("revisions", {})[key] = state["revision"] + 1
            target.setdefault("times", {})[key] = stamp
            target.setdefault("versions", {})[key] = version
            if key.startswith("disk:"):
                target.setdefault("verified", {})[key] = event == "Проверено без повторной загрузки"
        if direct and key.startswith("tg:") and not skip:
            # Unknown results survive edits to unrelated settings, independently of the scheduled send.
            unresolved = scheduled_slot.setdefault("unconfirmed", [])
            if value == "pending" and key not in unresolved:
                unresolved.append(key)
            elif value != "pending" and key in unresolved:
                unresolved.remove(key)
            if not unresolved:
                scheduled_slot.pop("unconfirmed", None)
        if skip and value == "pending":
            scheduled_slot[key] = value
        publisher.store(state, message + " · " + period, author, event=event)

    if c["tg"] and approved:
        for route in c["routes"]:
            publisher.registry.require_active_service_editor(actor, "assembly")
            key = f'tg:{route["cid"]}:{route["topic"]}'
            if only is not None and key not in only:
                continue
            deadline = scheduled_slot.get("retry_after", {}).get(key)
            if deadline is not None:
                if time.time() < deadline:
                    if direct and key not in results:
                        record(key, "failed", f"Telegram · {key[3:]} · повторите после снятия ограничения")
                    continue
                del scheduled_slot["retry_after"][key]
            if direct and results.get(key) in ("pending", "sent"):
                continue
            if not direct and key in scheduled_slot.get("unconfirmed", []):
                continue
            if direct and (scheduled_slot.get(key) == "pending" or key in scheduled_slot.get("unconfirmed", [])):
                if results.get(key) != "pending":
                    record(key, "pending", "Результат неизвестен. Проверьте чат " + key[3:])
                continue
            if results.get(key) in ("sent", "pending", "rejected"):
                continue
            try:
                label = await check_route(publisher.bot, route, actor, c)
            except recipient.RecipientError as exc:
                if not direct:
                    state["tg_error"] = {"release": release.start.isoformat()}
                if results.get(key) != "failed":
                    record(key, "failed", f"Telegram · {key[3:]} · {exc}")
                continue
            publisher.registry.require_active_service_editor(actor, "assembly")
            args = dict(chat_id=int(route["cid"]), caption=caption(c, period), parse_mode="HTML")
            if route["topic"]:
                args["message_thread_id"] = route["topic"]
            file = BufferedInputFile(images["tg"], filename=f"Собрание_{release.start}_1x1.png")
            before = scheduled_slot.get(key)
            label += " · " + ("Файл PNG" if route_mode(c, route) else "Фото")
            publisher.active_delivery[2] = key
            record(key, "pending", label + " · отправка")
            try:
                if route_mode(c, route):
                    await publisher.bot.send_document(document=file, **args)
                else:
                    await publisher.bot.send_photo(photo=file, **args)
            except (TelegramBadRequest, TelegramForbiddenError, TelegramMigrateToChat, TelegramRetryAfter) as exc:
                if skip:
                    if before is None:
                        scheduled_slot.pop(key, None)
                    else:
                        scheduled_slot[key] = before
                if isinstance(exc, TelegramRetryAfter):
                    scheduled_slot.setdefault("retry_after", {})[key] = time.time() + exc.retry_after
                    if not direct:
                        state["tg_error"] = {"release": release.start.isoformat()}
                    record(key, "failed", f"{label} · Telegram ограничил отправку на {exc.retry_after} с.")
                else:
                    record(key, "failed" if direct else "rejected",
                           label + " · Telegram отклонил отправку. Проверьте чат и тему.")
            except (TelegramAPIError, TimeoutError, asyncio.TimeoutError, OSError):
                record(key, "pending", label + " · результат неизвестен. Проверьте чат.")
            else:
                record(key, "sent", label + " · отправлено", event="Отправлено в Telegram")
            publisher.active_delivery[2] = None

    if not direct and approved and not any(k.startswith("tg:") and v == "failed" for k,v in results.items()):
        state.pop("tg_error", None)
    if not c["disk"]:
        return
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=70)) as client:
        for (index, fmt), path in paths.items():
            key = "disk:" + path
            if only is not None and key not in only:
                continue
            image = images["slide" if fmt == "16x9" else "tg"]
            digest = hashlib.sha256(image).hexdigest()
            if results.get(key) == digest or (not approved and key not in scheduled_slot.get("published", [])):
                continue
            publisher.registry.require_active_service_editor(actor, "assembly")
            if not disk_available():
                if results.get(key) != "failed":
                    record(key, "failed", "Яндекс Диск не подключён · " + path)
                continue
            try:
                credential = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "yandex"
                disk = Disk(client, credential.read_text().strip())
                target = await resolve_target(disk, release, c["folders"][index], path)
                owners = owners_of(state, target)
                if any(day > release.start.isoformat() for day, _, _ in owners):
                    if results.get(key) != "superseded":
                        record(key, "superseded", "Яндекс Диск · более новый выпуск уже занимает " + target)
                    continue
            except (OSError, aiohttp.ClientError, KeyError, RuntimeError, ValueError, TimeoutError, asyncio.TimeoutError):
                if results.get(key) != "failed":
                    record(key, "failed", "Яндекс Диск · не удалось открыть путь · " + path)
                continue
            publisher.registry.require_active_service_editor(actor, "assembly")
            try:
                publisher.active_delivery[2] = key
                outcome = await disk.publish(target, image, True)
            except (OSError, aiohttp.ClientError, KeyError, RuntimeError, ValueError, TimeoutError, asyncio.TimeoutError):
                if results.get(key) != "failed":
                    record(key, "failed", "Яндекс Диск · ошибка загрузки · " + path)
            else:
                # Only the newest release owning a fixed path may refresh it later.
                for _, other, owned in owners:
                    if other is not scheduled_slot:
                        other["published"].remove(owned)
                        del other["targets"][owned]
                        other.pop(owned, None)
                scheduled_slot.setdefault("targets", {})[key] = target
                published = scheduled_slot.setdefault("published", [])
                if key not in published:
                    published.append(key)
                scheduled_slot["publication"] = release.publish_at.isoformat()
                if direct and not skip and not (only is not None and scheduled_slot.get(key) == "failed"):
                    # Keep the separate scheduled verification requested by the user.
                    scheduled_slot.pop(key, None)
                uploaded = outcome == "uploaded and verified"
                status = "файл загружен" if uploaded else "файл уже на Диске"
                record(key, digest, f"Яндекс Диск · {status} · {target}",
                       event="Загружено на Диск" if uploaded else "Проверено без повторной загрузки")
            finally:
                publisher.active_delivery[2] = None

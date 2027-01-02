"""Private approval buttons for one prepared poster version."""
import asyncio
import secrets
import logging
from datetime import datetime
from urllib.parse import urlencode

from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from . import delivery, options, runtime
from .runtime import MOSCOW, approved_for


async def notify(pub, state, prepared, recipients):
    release, paths, images, version, period = prepared
    c = state["config"]
    at = release.publish_at.strftime("%d.%m.%Y · %H:%M мск")
    destinations = []
    if c["tg"]:
        for row in c["routes"]:
            label = row["cid"]
            if row["topic"]:
                label += " · " + (row.get("name") or f'тема {row["topic"]}')
            destinations.append("Telegram · " + label + (" · PNG" if options.route_mode(c, row) else " · фото"))
    for folder in dict.fromkeys(path.rsplit("/", 1)[0] for path in paths.values()):
        destinations.append("Диск · " + folder)
    summary = "Публикация " + at + "\n" + "\n".join(destinations)
    if len(summary.encode("utf-16-le")) > 1650:
        summary = f"Публикация {at}\nПолучателей: {len(destinations)}. Проверьте адреса в Афише."
    card = dict(key=secrets.token_urlsafe(16), version=version, users=[], at=release.publish_at.isoformat())
    previous = state.get("preview_card")
    if previous and previous["version"] == version:
        card = previous
    elif previous:
        pub.store(state, "Предыдущий предпросмотр утратил актуальность")
    state["preview_card"] = card
    buttons = []
    if approved_for(state, release) == version:
        summary += "\n✅ Уже одобрено"
    elif not c["mode"]:
        buttons.append(InlineKeyboardButton(text="Одобрить", callback_data="poster:" + card["key"]))
    if pub.app_url:
        url = pub.app_url + "?" + urlencode(dict(page="poster", service="assembly"))
        buttons.append(InlineKeyboardButton(text="Исправить", web_app=WebAppInfo(url=url)))
    failed = False
    for uid in recipients:
        try:
            for index, kind in enumerate(("tg", "slide")):
                pub.registry.require_active_service_editor(uid, "assembly")
                await pub.bot.send_photo(
                    uid, BufferedInputFile(images[kind], filename=kind + ".png"),
                    caption="Предпросмотр · " + period + ("\n" + summary if index else ""),
                    parse_mode=None,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[buttons]) if index and buttons else None,
                )
        except (TelegramAPIError, PermissionError, OSError, asyncio.TimeoutError):
            failed = True
        else:
            if uid not in card["users"]:
                card["users"].append(uid)
    if card["users"]:
        state["preview_sent_for"] = card["at"]
    return failed


async def approve_card(pub, actor, key):
    async with pub.lock:
        state = pub.read()
        c = state["config"]
        card = state.get("preview_card", {})
        pub.store(state, "Получен запрос на одобрение из Telegram", actor)
        stale = "Выпуск изменился. Запросите актуальный предпросмотр в Афише."

        def reject(reason):
            pub.store(state, "Одобрение отклонено · " + reason, actor)
            return reason

        pub.registry.require_active_service_editor(actor, "assembly")
        if (key != card.get("key") or actor not in card.get("users", [])
                or c["paused"] or c["mode"] or c["freq"] == 2):
            return reject(stale)
        now = datetime.now(MOSCOW)
        if now >= datetime.fromisoformat(card["at"]):
            return reject("Срок публикации прошёл.")
        anchor = datetime.fromisoformat(state["anchor"])
        release, _, _, version, period = await asyncio.to_thread(runtime.build, pub.root, pub.registry, c, now, anchor)
        pub.registry.require_active_service_editor(actor, "assembly")
        if datetime.now(MOSCOW) >= release.publish_at:
            return reject("Срок публикации прошёл.")
        if version != card["version"] or release.publish_at.isoformat() != card["at"]:
            return reject(stale)
        if approved_for(state, release) == version:
            return reject("Уже одобрено · " + card.get("author", "администратор"))
        if c["tg"]:
            # Bound concurrent requests and finish each batch before releasing the lock.
            for start in range(0, len(c["routes"]), 5):
                batch = c["routes"][start:start + 5]
                results = await asyncio.gather(
                    *(delivery.check_route(pub.bot, row, actor, c) for row in batch),
                    return_exceptions=True,
                )
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
            # A schedule or a template can change while Telegram checks recipients.
            fresh = await asyncio.to_thread(runtime.build, pub.root, pub.registry, c, now, anchor)
            if fresh[3] != version:
                return reject(stale)
        pub.registry.require_active_service_editor(actor, "assembly")
        if datetime.now(MOSCOW) >= release.publish_at:
            return reject("Срок публикации прошёл.")
        delivery.reopen_rejected(delivery.scheduled(state, release))
        state.update(actor=actor, checked=None)
        state.setdefault("approvals", {})[release.start.isoformat()] = version
        pub.store(state, "Выпуск одобрен в Telegram · " + period, actor, approval=version)
        return "Одобрено · публикация " + release.publish_at.strftime("%d.%m.%Y в %H:%M мск")


async def missed(pub, state, slot, actor, release):
    if slot.get("missed") or slot.get("published") or any(
        k.startswith("tg:") and v in ("sent", "pending") for k, v in slot.items()
    ):
        return
    when = release.publish_at.strftime("%d.%m.%Y в %H:%M мск")
    slot["missed"] = True
    text = "Публикация пропущена · нет одобрения на " + when
    pub.store(state, text)
    keyboard = None
    if pub.app_url:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="Открыть Афишу", web_app=WebAppInfo(url=pub.app_url + "?page=poster&service=assembly")
        )]])
    try:
        pub.registry.require_active_service_editor(actor, "assembly")
        await pub.bot.send_message(actor, text + ". Проверьте выпуск в Афише. Отправка возможна вручную.",
                                   parse_mode=None, reply_markup=keyboard)
    except (PermissionError, TelegramAPIError, OSError, asyncio.TimeoutError):
        pub.store(state, "Не удалось уведомить администратора о пропуске выпуска")


async def callback_result(pub, actor, key):
    from .recipient import RecipientError
    try:
        return await asyncio.wait_for(approve_card(pub, actor, key), timeout=7)
    except asyncio.TimeoutError:
        result = "Время ожидания истекло. Проверьте статус в Афише."
    except PermissionError:
        result = "Нет прав на одобрение выпуска."
    except RecipientError:
        result = "Не удалось проверить получателей. Проверьте чаты и темы в Афише."
    except Exception:
        result = "Техническая ошибка. Проверьте статус выпуска в Афише."
    # Never wait behind a long-running delivery before answering Telegram.
    if not pub.lock.locked():
        async with pub.lock:
            try:
                pub.store(pub.read(), "Одобрение отклонено · " + result, actor)
            except Exception:
                logging.getLogger(__name__).warning("История одобрения недоступна")
    return result

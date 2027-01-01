"""Private approval buttons for one prepared poster version."""
import asyncio
import secrets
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
    state["preview_card"] = card
    buttons = []
    if not c["mode"]:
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
        except (TelegramAPIError, PermissionError, OSError):
            failed = True
        else:
            card["users"].append(uid)
    if card["users"]:
        state["preview_sent_for"] = card["at"]
    return failed


async def approve_card(pub, actor, key):
    async with pub.lock:
        state = pub.read()
        c = state["config"]
        card = state.get("preview_card", {})
        stale = "Выпуск изменился. Откройте актуальную Афишу."
        pub.registry.require_active_service_editor(actor, "assembly")
        if (key != card.get("key") or actor not in card.get("users", [])
                or c["paused"] or c["mode"] or c["freq"] == 2):
            return stale
        now = datetime.now(MOSCOW)
        if now >= datetime.fromisoformat(card["at"]):
            return "Срок публикации прошёл."
        anchor = datetime.fromisoformat(state["anchor"])
        release, _, _, version, period = await asyncio.to_thread(runtime.build, pub.root, pub.registry, c, now, anchor)
        pub.registry.require_active_service_editor(actor, "assembly")
        if (version != card["version"] or release.publish_at.isoformat() != card["at"]
                or datetime.now(MOSCOW) >= release.publish_at):
            return stale
        if approved_for(state, release) == version:
            return "Уже одобрено · " + card.get("author", "администратор")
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
        pub.registry.require_active_service_editor(actor, "assembly")
        if datetime.now(MOSCOW) >= release.publish_at:
            return "Срок публикации прошёл."
        delivery.reopen_rejected(delivery.scheduled(state, release))
        state.update(actor=actor, checked=None)
        state.setdefault("approvals", {})[release.start.isoformat()] = version
        pub.store(state, "Выпуск одобрен в Telegram · " + period, actor)
        return "Одобрено · публикация " + release.publish_at.strftime("%d.%m.%Y в %H:%M мск")

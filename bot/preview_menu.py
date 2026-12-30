"""Персональное меню администраторов Mini App."""
import asyncio
import logging
import os
import secrets
import sqlite3
from time import monotonic
from urllib.parse import urlsplit

from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonCommands, MenuButtonDefault, MenuButtonWebApp, WebAppInfo,
)


def preview_url():
    url = os.getenv("REMINDER_TEST_PREVIEW_URL", "")
    if os.getenv("REMINDER_BOT_ENV") != "test" or not url.startswith("https://"):
        return None
    try:
        parts = urlsplit(url)
        if parts.hostname and not parts.username and not parts.fragment and parts.path.endswith("/index.html"):
            return url
    except ValueError:
        pass
    return None


async def upgrade_test_buttons(bot, registry, app_url, logger):
    """Replace only the configured TEST prototype after the live route starts."""
    old = preview_url()
    if not old or not app_url.startswith("https://") or old == app_url:
        return

    async def replace_buttons():
        for uid in (None, *registry.list_admin_ids()):
            try:
                button = await bot.get_chat_menu_button(chat_id=uid)
                if not isinstance(button, MenuButtonWebApp) or button.web_app.url != old:
                    continue
                if uid is not None and uid not in registry.list_admin_ids():
                    continue
                saved = await bot.set_chat_menu_button(
                    chat_id=uid, menu_button=MenuButtonWebApp(
                        text=button.text, web_app=WebAppInfo(url=app_url),
                    ),
                )
                if not saved:
                    logger.warning("Telegram не подтвердил замену кнопки TEST.")
            except TelegramAPIError:
                logger.warning("Не удалось обновить кнопку TEST в Telegram.")

    try:
        await asyncio.wait_for(replace_buttons(), timeout=15)
    except (asyncio.TimeoutError, sqlite3.Error):
        logger.warning("Проверка кнопок TEST прервана. Повтор при следующем запуске.")


def admin_names(registry):
    names, services = {}, {}
    admins = registry.list_admin_ids()
    for service in registry.list_services():
        sid = service["id"]
        labels = registry.service_admin_display_names(sid)
        for row in registry.list_service_admin_details(sid):
            uid = row["telegram_id"]
            services.setdefault(uid, []).append(service["name"])
            name = labels.get(uid) or row.get("username")
            if name:
                names.setdefault(uid, name)
    return {uid: names.get(uid, f"Администратор …{str(uid)[-4:]}") + " · " + ", ".join(labels)
            for uid, labels in services.items() if admins.get(uid) is False}


class PreviewMenu:
    def __init__(self, bot, owner, registry, url):
        self.bot = bot
        self.owner = owner
        self.registry = registry
        self.url = url
        self.lock = asyncio.Lock()
        self.token = None

    def allowed(self, actor):
        registry = self.registry()
        return actor == self.owner and registry is not None and registry.is_super_admin(actor)

    async def ensure_owner(self):
        async with self.lock:
            if self.allowed(self.owner) and await self.state(self.owner) is False:
                await self.bot.set_chat_menu_button(chat_id=self.owner, menu_button=MenuButtonWebApp(
                    text="Открыть", web_app=WebAppInfo(url=self.url)))

    async def state(self, uid):
        button = await self.bot.get_chat_menu_button(chat_id=uid)
        if isinstance(button, MenuButtonDefault):
            return await self._inherits_app()
        if isinstance(button, MenuButtonCommands):
            return False
        if isinstance(button, MenuButtonWebApp):
            if button.web_app.url == self.url:
                return True
            if button.web_app.url == preview_url():
                return False
        return None

    async def _inherits_app(self):
        default = await self.bot.get_chat_menu_button()
        return isinstance(default, MenuButtonWebApp) and default.web_app.url == self.url

    async def _off_button(self):
        # Restoring the default would reopen the same app for this chat.
        if await self._inherits_app():
            return MenuButtonCommands()
        return MenuButtonDefault()

    async def _set_and_verify(self, uid, target):
        if not await self.bot.set_chat_menu_button(chat_id=uid, menu_button=target):
            return False
        saved = await self.bot.get_chat_menu_button(chat_id=uid)
        return isinstance(saved, type(target)) and (
            not isinstance(saved, MenuButtonWebApp) or saved.web_app.url == self.url
        )

    async def revoke_if_removed(self, uid):
        async with self.lock:
            registry = self.registry()
            if uid == self.owner or uid in registry.list_admin_ids():
                return
            if await self.state(uid):
                target = await self._off_button()
                if uid not in registry.list_admin_ids() and not await self._set_and_verify(uid, target):
                    logging.getLogger(__name__).warning("Не удалось подтвердить снятие кнопки приложения.")

    async def save(self):
        failed = 0
        for uid in self.changed:
            try:
                current = await self.state(uid)
                target = await self._off_button() if current else MenuButtonWebApp(
                    text="Открыть", web_app=WebAppInfo(url=self.url))
                registry = self.registry()
                if (not self.allowed(self.owner) or uid not in admin_names(registry)
                        or current is not self.original[uid]):
                    failed += 1
                    continue
                if not await self._set_and_verify(uid, target):
                    failed += 1
            except TelegramAPIError:
                failed += 1
        self.token = None
        return ("Не удалось подтвердить изменений: " + str(failed) + ". Откройте список заново."
                if failed else "Настройки кнопки сохранены.")

    async def screen(self, actor, action):
        async with self.lock:
            if not self.allowed(actor):
                raise PermissionError
            if action == "open":
                self.token = secrets.token_hex(6)
                self.expires = monotonic() + 600
                self.names = admin_names(self.registry())
                self.original, self.changed = {}, set()
                self.page = 0
            else:
                token, _, operation = action.partition(":")
                if not self.token or token != self.token or monotonic() >= self.expires:
                    raise ValueError
                if operation == "save":
                    return await self.save(), self.back()
                if operation == "back":
                    self.token = None
                    return None, None
                if operation in ("next", "prev"):
                    self.page += 1 if operation == "next" else -1
                elif operation in ("0", "1") and int(operation) < len(self.visible):
                    uid = self.visible[int(operation)]
                    if self.original[uid] is not None:
                        self.changed.symmetric_difference_update({uid})
                else:
                    raise ValueError
            self.token = secrets.token_hex(6)

            def button(label, op):
                return InlineKeyboardButton(text=label, callback_data=f"preview:{self.token}:{op}")

            pages = max(1, (len(self.names) + 1) // 2)
            self.page = min(max(self.page, 0), pages - 1)
            self.visible = list(self.names)[2*self.page:2*self.page+2]
            rows = []
            text = ("⚙️ О системе › Доступ к приложению\n\n"
                    "Выберите, кому показывать кнопку «Открыть» в личном чате. "
                    "Бот проверяет права доступа к каждому служению.\n\n"
                    "Основной суперадминистратор · отдельная настройка")
            for index, uid in enumerate(self.visible):
                if uid not in self.original:
                    try:
                        self.original[uid] = await self.state(uid)
                    except TelegramAPIError:
                        self.original[uid] = None
                if self.original[uid] is None:
                    text += "\n" + self.names[uid][:100] + " · другое меню или чат недоступен"
                    continue
                checked = self.original[uid] != (uid in self.changed)
                rows.append([button(("☑️ " if checked else "⬜ ") + self.names[uid][:55], str(index))])
            if not self.names:
                text += "\nАдминистраторов служений пока нет."
            if pages > 1:
                text += f"\nСтраница {self.page+1} из {pages}"
                rows.append(([button("← Пред.", "prev")] if self.page else []) +
                            ([button("След. →", "next")] if self.page+1 < pages else []))
            rows.append(([button("Сохранить", "save")] if self.changed else []) +
                        [button("⬅️ Назад", "back")])
            return text, InlineKeyboardMarkup(inline_keyboard=rows)

    @staticmethod
    def back():
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="⬅️ К сведениям", callback_data="menu:system_info")]])

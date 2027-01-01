"""Персональное меню администраторов Mini App."""
import asyncio
import logging
import os
import sqlite3
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    MenuButtonCommands, MenuButtonDefault, MenuButtonWebApp, WebAppInfo,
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


class AdminAppMenu:
    """Keep the personal Mini App shortcut in sync with administrator roles."""

    def __init__(self, bot, registry, url):
        self.bot = bot
        self.registry = registry
        self.url = url
        self.locks = WeakValueDictionary()

    async def sync_all(self):
        try:
            admins = self.registry.list_admin_ids()
        except sqlite3.Error:
            logging.getLogger(__name__).warning("Не удалось прочитать администраторов для кнопки приложения.")
            return
        for uid in admins:
            await self.sync(uid)

    async def sync(self, uid, *, removed=False):
        try:
            # A slow Telegram response must not block other administrators.
            async with self.locks.setdefault(uid, asyncio.Lock()):
                await asyncio.wait_for(self._sync_locked(uid, removed), timeout=10)
        except (TelegramAPIError, asyncio.TimeoutError, OSError, sqlite3.Error):
            logging.getLogger(__name__).warning("Не удалось обновить личную кнопку приложения в Telegram.")

    async def _sync_locked(self, uid, removed):
        admin = uid in self.registry.list_admin_ids()
        if not admin and not removed:
            return
        current = await self.state(uid, check_label=admin)
        if current is None or current == admin:
            return
        target = (MenuButtonWebApp(text="Открыть", web_app=WebAppInfo(url=self.url))
                  if admin else await self._off_button())
        # A concurrent change of role schedules its own sync under the same lock.
        if (uid in self.registry.list_admin_ids()) != admin:
            return
        if not await self._set_and_verify(uid, target):
            logging.getLogger(__name__).warning("Telegram не подтвердил изменение кнопки приложения.")

    async def state(self, uid, *, check_label):
        button = await self.bot.get_chat_menu_button(chat_id=uid)
        if isinstance(button, MenuButtonDefault):
            return await self._inherits_app(check_label=check_label)
        if isinstance(button, MenuButtonCommands):
            return False
        if isinstance(button, MenuButtonWebApp):
            if button.web_app.url == self.url:
                return not check_label or button.text == "Открыть"
            if button.web_app.url == preview_url():
                return False
        return None

    async def _inherits_app(self, *, check_label=False):
        default = await self.bot.get_chat_menu_button()
        return (isinstance(default, MenuButtonWebApp) and default.web_app.url == self.url
                and (not check_label or default.text == "Открыть"))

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
            not isinstance(saved, MenuButtonWebApp) or (saved.web_app.url == self.url and saved.text == target.text)
        )

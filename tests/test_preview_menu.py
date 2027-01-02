import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.types import MenuButtonCommands, MenuButtonDefault, MenuButtonWebApp, WebAppInfo

from bot.preview_menu import AdminAppMenu, preview_url, upgrade_test_buttons


URL = "https://example.org/demo/index.html"


class AdminAppMenuTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = AsyncMock()
        self.roles = {1: True, 2: False, 3: False}
        self.registry = MagicMock()
        self.registry.list_admin_ids.return_value = self.roles
        self.menus = {}
        self.bot.get_chat_menu_button.side_effect = lambda chat_id=None: self.menus.get(chat_id, MenuButtonDefault())
        self.bot.set_chat_menu_button.side_effect = self.set_button
        self.menu = AdminAppMenu(self.bot, self.registry, URL)

    def set_button(self, chat_id, menu_button):
        self.menus[chat_id] = menu_button
        return True

    @patch.dict(os.environ, REMINDER_TEST_PREVIEW_URL=URL, REMINDER_BOT_ENV="test")
    async def test_upgrade_only_existing_test_buttons(self):
        live = "https://example.org/reports/app"
        old = MenuButtonWebApp(text="Открыть", web_app=WebAppInfo(url=URL))
        disabled = MenuButtonCommands()
        other = MenuButtonWebApp(text="Сайт", web_app=WebAppInfo(url=URL + "?other"))
        self.menus.update({None: old, 1: old, 2: disabled, 3: other, 4: old})
        for _ in range(2):
            await upgrade_test_buttons(self.bot, self.registry, live, MagicMock())
        self.assertEqual(self.bot.set_chat_menu_button.await_count, 2)
        for uid in (None, 1):
            self.assertEqual(self.menus[uid].web_app.url, live)
            self.assertEqual(self.menus[uid].text, old.text)
        self.assertIs(self.menus[2], disabled)
        self.assertIs(self.menus[3], other)
        self.assertIs(self.menus[4], old)

    @patch.dict(os.environ, REMINDER_TEST_PREVIEW_URL=URL, REMINDER_BOT_ENV="prod")
    async def test_no_production_upgrade(self):
        await upgrade_test_buttons(self.bot, self.registry, "https://example.org/reports/app", MagicMock())
        self.bot.get_chat_menu_button.assert_not_awaited()
        self.bot.set_chat_menu_button.assert_not_awaited()

    async def test_startup_enables_disabled_and_new_admins_only_once(self):
        self.menus[2] = MenuButtonCommands()
        for _ in range(2):
            await self.menu.sync_all()
        self.assertEqual(self.bot.set_chat_menu_button.await_count, 3)
        self.assertEqual(set(self.menus), {1, 2, 3})
        for button in self.menus.values():
            self.assertEqual(button.text, "Открыть")
            self.assertEqual(button.web_app.url, URL)

    async def test_unreachable_chat_does_not_block_others_and_start_retries(self):
        from aiogram.exceptions import TelegramBadRequest
        get = self.bot.get_chat_menu_button.side_effect
        def unavailable(chat_id=None):
            if chat_id == 2:
                raise TelegramBadRequest(method=MagicMock(), message="chat not found")
            return get(chat_id)
        self.bot.get_chat_menu_button.side_effect = unavailable
        with self.assertLogs("bot.preview_menu", level="WARNING"):
            await self.menu.sync_all()
        self.assertEqual(set(self.menus), {1, 3})
        self.bot.get_chat_menu_button.side_effect = get
        await self.menu.sync(2)
        self.assertEqual(self.menus[2].web_app.url, URL)

    async def test_non_admin_and_loss_of_role_during_lookup(self):
        await self.menu.sync(4)
        self.bot.get_chat_menu_button.assert_not_awaited()
        def remove(chat_id):
            del self.roles[chat_id]
            return MenuButtonCommands()
        self.bot.get_chat_menu_button.side_effect = remove
        await self.menu.sync(2)
        self.bot.set_chat_menu_button.assert_not_awaited()

    async def test_revoke_only_after_last_role_and_allow_reassignment(self):
        self.menus[None] = MenuButtonWebApp(text="Приложение", web_app=WebAppInfo(url=URL))
        await self.menu.sync(2, removed=True)
        self.assertEqual(self.menus[2].text, "Открыть")
        del self.roles[2]
        await self.menu.sync(2, removed=True)
        self.assertIsInstance(self.menus[2], MenuButtonCommands)
        self.roles[2] = False
        await self.menu.sync(2)
        self.assertIsInstance(self.menus[2], MenuButtonWebApp)
        self.assertEqual(self.menus[None].text, "Приложение")

    async def test_refresh_old_label_only_for_admin(self):
        old = MenuButtonWebApp(text="Приложение", web_app=WebAppInfo(url=URL))
        self.menus[1] = self.menus[2] = old
        await self.menu.sync(1)
        self.assertEqual(self.menus[1].text, "Открыть")
        del self.roles[2]
        await self.menu.sync(2, removed=True)
        self.assertIsInstance(self.menus[2], MenuButtonDefault)

    async def test_preserve_other_personal_menu(self):
        self.menus[2] = MenuButtonWebApp(text="Другое", web_app=WebAppInfo(url=URL+"?other"))
        await self.menu.sync(2)
        self.bot.set_chat_menu_button.assert_not_awaited()

    async def test_revoke_restores_default_and_checks_readback(self):
        await self.menu.sync(2)
        del self.roles[2]
        await self.menu.sync(2, removed=True)
        self.assertIsInstance(self.menus[2], MenuButtonDefault)
        self.bot.set_chat_menu_button.side_effect = lambda **kwargs: True
        with self.assertLogs("bot.preview_menu", level="WARNING"):
            await self.menu.sync(3)

    def test_only_test_https(self):
        with patch.dict(os.environ, REMINDER_TEST_PREVIEW_URL=URL, REMINDER_BOT_ENV="prod"):
            self.assertIsNone(preview_url())
            os.environ["REMINDER_BOT_ENV"] = "test"
            self.assertEqual(preview_url(), URL)
            os.environ["REMINDER_TEST_PREVIEW_URL"] = "http://example.org/index.html"
            self.assertIsNone(preview_url())

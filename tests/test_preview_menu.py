import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.types import MenuButtonDefault, MenuButtonWebApp, WebAppInfo

from bot.preview_menu import PreviewMenu, preview_url


URL = "https://example.org/demo/index.html"


class PreviewMenuTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = AsyncMock()
        self.roles = {1: True, 2: False, 3: False}
        self.registry = MagicMock()
        self.registry.list_admin_ids.return_value = self.roles
        self.registry.is_super_admin.side_effect = lambda uid: self.roles.get(uid) is True
        self.registry.list_services.return_value = [
            {"id": "a", "name": "Кухня"}, {"id": "b", "name": "Звук"}]
        self.registry.service_admin_display_names.return_value = {2: "Иван", 3: "Ольга"}
        self.registry.list_service_admin_details.side_effect = lambda sid: [
            {"telegram_id": i} for i in ([1, 2, 3] if sid == "a" else [2])]
        self.menus = {}
        self.bot.get_chat_menu_button.side_effect = lambda chat_id: self.menus.get(chat_id, MenuButtonDefault())
        self.bot.set_chat_menu_button.side_effect = self.set_button
        self.menu = PreviewMenu(self.bot, 1, lambda: self.registry, URL)

    def set_button(self, chat_id, menu_button):
        self.menus[chat_id] = menu_button
        return True

    async def test_private_grant_revoke_and_stale_buttons(self):
        _, keys = await self.menu.screen(1, "open")
        self.assertIn("Иван · Кухня, Звук", keys.inline_keyboard[0][0].text)
        old = self.menu.token
        await self.menu.screen(1, old + ":0")
        with self.assertRaises(ValueError):
            await self.menu.screen(1, old + ":save")
        self.bot.set_chat_menu_button.assert_not_awaited()
        await self.menu.screen(1, self.menu.token + ":save")
        self.assertEqual(list(self.menus), [2])
        self.assertEqual(self.menus[2].web_app.url, URL)
        await self.menu.revoke_if_removed(2)
        self.assertIsInstance(self.menus[2], MenuButtonWebApp)
        del self.roles[2]
        await self.menu.revoke_if_removed(2)
        self.assertIsInstance(self.menus[2], MenuButtonDefault)

    async def test_owner_and_current_role_required(self):
        with self.assertRaises(PermissionError):
            await self.menu.screen(2, "open")
        await self.menu.screen(1, "open")
        await self.menu.screen(1, self.menu.token + ":0")
        del self.roles[2]
        await self.menu.screen(1, self.menu.token + ":save")
        self.bot.set_chat_menu_button.assert_not_awaited()

    async def test_preserve_other_menu(self):
        self.menus[2] = MenuButtonWebApp(text="Другое", web_app=WebAppInfo(url=URL+"?other"))
        await self.menu.screen(1, "open")
        await self.menu.screen(1, self.menu.token + ":0")
        await self.menu.screen(1, self.menu.token + ":save")
        self.bot.set_chat_menu_button.assert_not_awaited()

    def test_only_test_https(self):
        with patch.dict(os.environ, REMINDER_TEST_PREVIEW_URL=URL, REMINDER_BOT_ENV="prod"):
            self.assertIsNone(preview_url())
            os.environ["REMINDER_BOT_ENV"] = "test"
            self.assertEqual(preview_url(), URL)
            os.environ["REMINDER_TEST_PREVIEW_URL"] = "http://example.org/index.html"
            self.assertIsNone(preview_url())

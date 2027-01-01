import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.types import MenuButtonCommands, MenuButtonDefault, MenuButtonWebApp, WebAppInfo

from bot.preview_menu import PreviewMenu, preview_url, upgrade_test_buttons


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
        self.bot.get_chat_menu_button.side_effect = lambda chat_id=None: self.menus.get(chat_id, MenuButtonDefault())
        self.bot.set_chat_menu_button.side_effect = self.set_button
        self.menu = PreviewMenu(self.bot, 1, lambda: self.registry, URL)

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

    async def toggle_first(self):
        await self.menu.screen(1, "open")
        await self.menu.screen(1, self.menu.token + ":0")
        message, _ = await self.menu.screen(1, self.menu.token + ":save")
        return message

    async def test_uncheck_overrides_matching_default_and_can_be_reversed(self):
        default = MenuButtonWebApp(text="Приложение", web_app=WebAppInfo(url=URL))
        self.menus[None] = self.menus[2] = default
        self.assertIn("сохранены", await self.toggle_first())
        self.assertIsInstance(self.menus[2], MenuButtonCommands)
        self.assertIs(await self.menu.state(2), False)
        self.assertIn("сохранены", await self.toggle_first())
        self.assertIs(await self.menu.state(2), True)
        self.assertIs(self.menus[None], default)

    async def test_revoke_inherited_app_without_a_personal_override(self):
        self.menus[None] = MenuButtonWebApp(text="Приложение", web_app=WebAppInfo(url=URL))
        self.assertIs(await self.menu.state(2), True)
        del self.roles[2]
        await self.menu.revoke_if_removed(2)
        self.assertIsInstance(self.menus[2], MenuButtonCommands)
        self.assertIs(await self.menu.state(2), False)
        self.assertIs(await self.menu.state(3), True)

    async def test_remove_access_checks_default_and_verifies_chat(self):
        self.menus[None] = self.menus[2] = MenuButtonWebApp(text="Открыть", web_app=WebAppInfo(url=URL))
        del self.roles[2]
        await self.menu.revoke_if_removed(2)
        self.assertIsInstance(self.menus[2], MenuButtonCommands)
        self.bot.get_chat_menu_button.assert_awaited_with(chat_id=2)
        self.assertIsInstance(self.menus[None], MenuButtonWebApp)

    async def test_uncheck_restores_unrelated_default_and_detects_failed_readback(self):
        self.menus[None] = MenuButtonWebApp(text="Сайт", web_app=WebAppInfo(url=URL + "?other"))
        self.menus[2] = MenuButtonWebApp(text="Открыть", web_app=WebAppInfo(url=URL))
        self.assertIn("сохранены", await self.toggle_first())
        self.assertIsInstance(self.menus[2], MenuButtonDefault)
        self.menus[2] = MenuButtonWebApp(text="Открыть", web_app=WebAppInfo(url=URL))
        self.bot.set_chat_menu_button.side_effect = lambda **kwargs: True
        self.assertIn("Не удалось", await self.toggle_first())
        del self.roles[2]
        with self.assertLogs("bot.preview_menu", level="WARNING"):
            await self.menu.revoke_if_removed(2)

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

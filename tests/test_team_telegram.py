import asyncio
import shutil
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import identity_sync, team_telegram
from bot.team_binding import binding_account, binding_info
from tests import test_handlers
from tests.test_team_directory import TeamFixture


class TelegramTest(TeamFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        identity_sync.prepare(self.db)
        self.db.commit()

    def test_profile_refresh(self):
        async def run():
            bot = SimpleNamespace(get_chat=AsyncMock())
            chat = SimpleNamespace(id=3001, type="private", username="Updated")
            bot.get_chat.return_value = chat
            args = self.registry, bot, 1001, "kitchen", self.key
            cache = {}
            await team_telegram.refresh_profile(*args, cache)
            await team_telegram.refresh_profile(*args, cache)
            bot.get_chat.assert_awaited_once_with(3001)
            # On Python 3.10 wait_for raises a separate asyncio exception.
            class LegacyTimeout(Exception):
                pass

            with patch.object(asyncio, "TimeoutError", LegacyTimeout):
                for error in (TimeoutError, LegacyTimeout):
                    bot.get_chat.side_effect = error
                    await team_telegram.refresh_profile(*args, {})
                    self.assertEqual(self.registry.known_telegram_id("updated"), 3001)
            bot.get_chat.side_effect = None
            chat.username = None
            await team_telegram.refresh_profile(*args, {})
            self.assertIsNone(self.registry.known_telegram_id("updated"))
            self.assertEqual(binding_account(self.db, self.key), 3001)
        asyncio.run(run())

    def test_links(self):
        args = self.registry, 1001, self.key, "rev", "test_bot"
        token = team_telegram.issue_link(*args).split("bind_")[1]
        self.assertIsNone(team_telegram.take_link(self.registry, 2001, token))
        with patch.object(team_telegram, "monotonic", return_value=float("inf")):
            self.assertIsNone(team_telegram.take_link(self.registry, 1001, token))

    def test_private_flow(self):
        async def run():
            h = test_handlers.ServiceManagementHandlerTest()
            h.setUp()
            self.addCleanup(h.doCleanups)
            h.context.team_enabled = True
            h.context.service_registry = self.registry
            actor = 1001
            revision = binding_info(self.registry, self.db, actor, self.key)["revision"]
            link = team_telegram.issue_link(self.registry, actor, self.key, revision, "test_bot")
            msg = h.message(actor, "/start " + link.split("start=")[1])
            await h.message_handler("on_start")(msg)
            request = msg.answer.await_args.kwargs["reply_markup"].keyboard[0][0].request_users
            share = h.message(actor, "")
            share.users_shared = SimpleNamespace(request_id=request.request_id,
                                                users=[SimpleNamespace(user_id=7788, username="New_name")])
            await h.message_handler("on_users_shared")(share)
            button = share.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
            callback = SimpleNamespace(data=button.callback_data, from_user=msg.from_user,
                                       answer=AsyncMock(), message=h.message(actor, ""))
            self.assertEqual(binding_account(self.db, self.key), 3001)
            await h.callback_handler("on_team_binding")(callback)
            self.assertEqual(binding_account(self.db, self.key), 7788)
            await h.callback_handler("on_team_binding")(callback)
            self.assertIn("устарел", callback.answer.await_args.args[0])
        asyncio.run(run())

    @unittest.skipUnless(shutil.which("node"), "node unavailable")
    def test_ui(self):
        subprocess.run(["node", "--test", str(Path(__file__).with_name("team_telegram_ui.test.js"))],
                       check=True, stdout=subprocess.PIPE)

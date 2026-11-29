import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from aiohttp.test_utils import make_mocked_request

from bot.config import _telegram_webhook_config
from bot.telegram_webhook import UpdateHandler, _register


class TelegramWebhookTest(unittest.IsolatedAsyncioTestCase):
    def test_requires_complete_valid_configuration(self):
        self.assertIsNone(_telegram_webhook_config(None, None, None))
        for url, port, secret in (
            ("https://example.org/telegram/test", None, "secret"),
            ("http://example.org/telegram/test", "9010", "secret"),
            ("https://example.org/telegram/{token}", "9010", "secret"),
            ("https://example.org/telegram/test", "99999", "secret"),
            ("https://example.org/telegram/test", "9010", "not a secret"),
        ):
            with self.subTest(url=url, port=port, secret=secret):
                with self.assertRaises(RuntimeError):
                    _telegram_webhook_config(url, port, secret)

    async def test_header_guards_dispatch(self):
        dispatcher = SimpleNamespace(feed_webhook_update=AsyncMock(return_value=None))
        bot = SimpleNamespace(session=SimpleNamespace(json_loads=json.loads))
        handler = UpdateHandler(
            dispatcher, bot, handle_in_background=False, secret_token="secret",
        )
        header = "X-Telegram-Bot-Api-Secret-Token"
        path = "/telegram/test"
        for token in ("", "wrong", "секрет"):
            request = make_mocked_request("POST", path, headers={header: token})
            self.assertEqual((await handler.handle(request)).status, 401)
        dispatcher.feed_webhook_update.assert_not_awaited()

        request = make_mocked_request("POST", path, headers={header: "secret"})
        update = {"update_id": 123}
        request.read = AsyncMock(return_value=json.dumps(update).encode())
        self.assertEqual((await handler.handle(request)).status, 200)
        dispatcher.feed_webhook_update.assert_awaited_once_with(bot, update)

    async def test_registration_preserves_pending_updates(self):
        config = _telegram_webhook_config(
            "https://example.org/telegram/test", "9010", "secret",
        )
        bot = SimpleNamespace(me=AsyncMock(), set_webhook=AsyncMock(return_value=True))
        dispatcher = MagicMock()
        dispatcher.resolve_used_update_types.return_value = ["message", "poll_answer"]
        await _register(bot, dispatcher, config, MagicMock())
        bot.set_webhook.assert_awaited_once_with(
            url=config.url, secret_token=config.secret, max_connections=1,
            allowed_updates=["message", "poll_answer"], drop_pending_updates=False,
        )

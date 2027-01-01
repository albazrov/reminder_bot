import os
import tempfile
import unittest
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bot.posters.recipient import RecipientError, chat_id, resolve
from bot.posters.runtime import DEFAULT
from bot.posters.web import install


class PosterRecipient(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = AsyncMock()
        self.bot.id = 42
        self.chat = Record(id=-12345, type="group", title="Команда",
                           permissions=Record(can_send_photos=True, can_send_documents=False))
        def chat(cid):
            self.assertEqual(cid, self.chat.id)
            return self.chat

        self.bot.get_chat.side_effect = chat
        self.members = {42: Record(status="member"), 25: Record(status="administrator")}

        def member(cid, uid):
            self.assertEqual(cid, self.chat.id)
            return self.members[uid]

        self.bot.get_chat_member.side_effect = member

    async def lookup(self, document=False):
        return await resolve(self.bot, str(self.chat.id), 25, document=document)

    async def test_group_regular_member_and_default_permissions(self):
        self.assertEqual(await self.lookup(), "Команда · Группа")
        with self.assertRaisesRegex(RecipientError, "Бот reminder.*файлы"):
            await self.lookup(True)
        self.assertEqual(await self.lookup(False), "Команда · Группа")
        self.members[42] = Record(status="administrator")
        self.assertEqual(await self.lookup(True), "Команда · Группа")
        self.members[25] = Record(status="member")
        with self.assertRaisesRegex(RecipientError, "Вы не можете"):
            await self.lookup(True)

    async def test_supergroup_individual_permissions_and_membership(self):
        self.chat.id = -1001234567890
        self.chat.type = "supergroup"
        self.members[42] = Record(status="restricted", is_member=True,
                                  can_send_documents=True, can_send_photos=False)
        with self.assertRaisesRegex(RecipientError, "файлы"):
            await self.lookup(True)
        self.chat.permissions.can_send_documents = True
        self.assertEqual(await self.lookup(True), "Команда · Супергруппа")
        with self.assertRaisesRegex(RecipientError, "фото"):
            await self.lookup()
        self.members[42].is_member = False
        with self.assertRaisesRegex(RecipientError, "Добавьте бота"):
            await self.lookup(True)
        self.members[42].is_member = True
        self.members[25] = Record(status="left")
        with self.assertRaisesRegex(RecipientError, "не состоите"):
            await self.lookup(True)

    async def test_channel_still_requires_publish_rights(self):
        self.chat.type = "channel"
        self.members[25] = Record(status="creator")
        self.members[42] = Record(status="administrator", can_post_messages=False)
        with self.assertRaisesRegex(RecipientError, "боту"):
            await self.lookup()
        self.members[42].can_post_messages = True
        self.assertEqual(await self.lookup(), "Команда · Канал")
        self.members[25] = Record(status="member")
        with self.assertRaisesRegex(RecipientError, "У вас"):
            await self.lookup()

    async def test_no_private_chats_or_invalid_ids(self):
        for value in ("123", "0", "-0", "-01", "-100x", "-9999999999999999", ""):
            with self.assertRaises(RecipientError):
                chat_id(value)
        self.chat.type = "private"
        with self.assertRaises(RecipientError):
            await self.lookup()
        self.bot.get_chat_member.assert_not_called()

    async def test_actor_lookup_denied_to_ordinary_bot(self):
        self.bot.get_chat_member.side_effect = [
            self.members[42], TelegramBadRequest(method=MagicMock(), message="member list inaccessible")
        ]
        with self.assertRaisesRegex(RecipientError, "администратором"):
            await self.lookup()

    async def test_safe_errors(self):
        for exc, label in [
            (TelegramBadRequest(method=MagicMock(), message="chat not found"), "не найден"),
            (TelegramForbiddenError(method=MagicMock(), message="private"), "нет доступа"),
            (TelegramRetryAfter(method=MagicMock(), message="private", retry_after=17), "17 с"),
            (TimeoutError(), "не ответил"),
        ]:
            self.bot.get_chat.side_effect = exc
            with self.assertRaisesRegex(RecipientError, label):
                await self.lookup()

    async def test_preview_and_save_recheck_same_media(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, REMINDER_POSTER_ROOT=folder), patch(
            "bot.report_server.telegram_actor", return_value=25
        ), patch("bot.posters.web.build") as build:
            from datetime import datetime
            from bot.posters.runtime import MOSCOW, occurrence
            config = dict(DEFAULT, paused=False, tg=True, cid=str(self.chat.id))
            now = datetime.now(MOSCOW)
            build.return_value = occurrence(config,now,now), {}, {}, "ok", "Период"
            app = web.Application()
            install(app, MagicMock(), self.bot, "test")
            async with TestClient(TestServer(app)) as client:
                body = dict(config=config,revision=0)
                data = await (await client.post("/reports/posters?action=preview", json=body)).json()
                self.assertEqual(data["channel"], "Команда · Группа")
                self.chat.permissions.can_send_photos = False
                reply = await client.post("/reports/posters?action=save",json=dict(body,fingerprint="ok"))
                self.assertEqual(reply.status,400)
                error = await reply.json()
                self.assertEqual(error["field"],"cid")
                self.assertIn("фото",error["error"])
                reply = await client.post("/reports/posters?action=save",json=dict(body,config=dict(config,paused=True)))
                self.assertEqual(reply.status,400)
                config["sendAs"] = 1
                reply = await client.post("/reports/posters?action=preview",json=body)
                self.assertIn("файлы",(await reply.json())["error"])
                self.chat.permissions.can_send_documents = True
                reply = await client.post("/reports/posters?action=save",json=dict(body,fingerprint="ok"))
                self.assertEqual(reply.status,200)
                saved = await (await client.post("/reports/posters")).json()
                self.assertEqual(saved["channel"], "Команда · Группа")
                self.assertEqual(saved["config"]["sendAs"],1)
                self.bot.get_chat.side_effect = TimeoutError()
                reply = await client.post("/reports/posters?action=save",json={
                    "revision":saved["revision"], "config":dict(config,paused=True)})
                self.assertEqual(reply.status,200)
                paused = await (await client.post("/reports/posters")).json()
                self.assertTrue(paused["config"]["paused"])
                self.assertIn("не ответил",paused["recipientError"])
            self.bot.send_photo.assert_not_called()
            self.bot.send_document.assert_not_called()

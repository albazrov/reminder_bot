import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from bot.posters.reading_service import FILES, MOSCOW, ROOT, ReadingPlan, next_time, week
from bot.posters.web import install


class Reading(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, REMINDER_BOT_ENV="test"))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bot = AsyncMock(return_value=[1, 2, 3])
        self.bot.get_chat.return_value = MagicMock(username=None, active_usernames=[])
        self.registry = MagicMock()
        self.client = self.registry.max_client = AsyncMock()
        self.client.request.return_value = {"chat_id": -123, "is_public": False}
        self.client.reading_attachment.return_value = {"type": "file"}
        self.plan = ReadingPlan(self.root, self.registry, self.bot)
        self.now = datetime(2027, 1, 3, 18, tzinfo=MOSCOW)
        self.c = dict(self.plan.read()["config"], tg="-100123456789", enabled=True)
        self.resolve = self.enterContext(patch("bot.posters.recipient.resolve", new_callable=AsyncMock))
        buf = BytesIO()
        Image.new("RGB", (4, 8)).save(buf, "PNG")
        self.fetch = self.enterContext(patch("bot.posters.reading_service.download",
                                           new=AsyncMock(return_value=dict.fromkeys(FILES, buf.getvalue()))))

    async def save(self, revision=0):
        return await self.plan.handle("reading-save", 1, dict(config=self.c, revision=revision), self.now)

    def test_calendar(self):
        self.assertEqual(week(self.now.date(), ROOT)[1], ROOT + "/02 нед 04.01-10.01")
        self.assertTrue(week(self.now.date()-timedelta(days=7), ROOT)[1].endswith("01 нед 28.12-03.01"))
        self.assertTrue(week(self.now.replace(month=12,day=26).date(), ROOT)[1].endswith("53 нед 27.12-31.12"))
        self.assertEqual(next_time(self.c, self.now+timedelta(minutes=1)), self.now+timedelta(days=7))
        self.assertEqual(next_time(dict(self.c, day=0), self.now), self.now+timedelta(days=1))

    async def test_no_duplicates_after_restart(self):
        await self.save()
        await self.plan.tick(self.now-timedelta(minutes=1))
        self.bot.assert_not_awaited()
        await asyncio.gather(self.plan.tick(self.now), self.plan.tick(self.now))
        await ReadingPlan(self.root, self.registry, self.bot).tick(self.now)
        self.bot.assert_awaited_once()
        album = self.bot.await_args.args[0]
        self.assertEqual([x.media.filename for x in album.media], list(FILES))
        self.assertIn("4 января", album.media[0].caption)
        self.assertIsNone(album.media[1].caption)
        await self.plan.tick(self.now+timedelta(days=7))
        self.assertEqual(self.bot.await_count, 2)

    async def test_missing_and_revoked(self):
        await self.save()
        self.fetch.side_effect = OSError
        await self.plan.tick(self.now)
        await self.plan.tick(self.now)
        self.bot.send_message.assert_not_awaited()
        await self.plan.tick(self.now+timedelta(minutes=1))
        await self.plan.tick(self.now+timedelta(minutes=4))
        self.bot.send_message.assert_awaited_once()
        self.registry.require_active_service_editor.side_effect = PermissionError
        with self.assertRaises(PermissionError):
            await self.plan.tick(self.now+timedelta(days=7))
        self.bot.assert_not_awaited()

    async def test_both_destinations_timeout(self):
        self.c.update(max="-123", photos=True)
        await self.save()
        self.bot.side_effect = TimeoutError
        await self.plan.tick(self.now)
        await self.plan.tick(self.now)
        self.bot.assert_awaited_once()
        self.assertEqual(self.client.reading_attachment.await_count, 3)
        self.assertEqual(self.plan.read()["sent"]["2027-01-04"], dict(tg="pending", max="sent"))

    async def test_isolation(self):
        self.assertTrue(self.c["root"].startswith("/TEST/"))
        for path in (ROOT, "/TEST/ПЛАН ЧТЕНИЯ/../other", "/TEST/other"):
            with self.assertRaises(ValueError):
                self.plan.validate(dict(self.c, root=path))
        self.bot.get_chat.return_value.username = "public"
        with self.assertRaises(ValueError):
            await self.save()
        self.bot.get_chat.return_value.username = None
        await self.save()
        with self.assertRaises(ValueError):
            await self.save()
        with patch.dict(os.environ, REMINDER_BOT_ENV="prod"):
            self.assertFalse(ReadingPlan(self.root,self.registry,self.bot).read()["config"]["enabled"])

    async def test_web(self):
        app = web.Application()
        with patch.dict(os.environ, REMINDER_POSTER_ROOT=str(self.root)), patch(
            "bot.report_server.telegram_actor", return_value=None
        ) as actor:
            install(app, self.registry, self.bot, "test")
            async with TestClient(TestServer(app)) as client:
                url = "/reports/posters?action=reading"
                self.assertEqual((await client.post(url)).status,403)
                actor.return_value = 1
                self.assertEqual((await client.post(url)).status,200)
                self.registry.require_active_service_editor.side_effect = PermissionError
                self.assertEqual((await client.post(url)).status,403)

    async def test_only_retry_explicit_attachment_processing(self):
        from bot.max_api import AttachmentNotReady

        self.c.update(tg="", max="-123")
        await self.save()
        self.client.send_message.side_effect = [AttachmentNotReady(), True, True, True]
        with patch("bot.posters.reading_service.asyncio.sleep", new_callable=AsyncMock):
            await self.plan.tick(self.now)
        calls = self.client.send_message.await_args_list
        self.assertEqual(len(calls), 4)
        self.assertTrue(all(len(call.kwargs["attachments"]) == 1 for call in calls))
        self.assertIn("4 января", calls[1].args[1])
        self.assertEqual([call.args[1] for call in calls[2:]], ["", ""])
        self.assertEqual(self.plan.read()["sent"]["2027-01-04"], {"max": "sent"})

    async def test_partial_max_files_not_repeated(self):
        self.c.update(tg="", max="-123")
        await self.save()
        self.client.send_message.side_effect = [True, TimeoutError()]
        await self.plan.tick(self.now)
        await ReadingPlan(self.root, self.registry, self.bot).tick(self.now)
        self.assertEqual(self.client.send_message.await_count, 2)
        self.assertIn("1 из 3", self.plan.read()["status"])
        self.assertEqual(self.plan.read()["sent"]["2027-01-04"]["max"], "pending")

    async def test_photo_dimensions(self):
        buf = BytesIO()
        Image.new("RGB", (21, 1)).save(buf, "PNG")
        self.fetch.return_value[FILES[1]] = buf.getvalue()
        self.c.update(photos=True)
        preview = await self.plan.handle("reading-preview", 1, dict(config=self.c, revision=0), self.now)
        self.assertIn(FILES[1], preview["warning"])
        self.assertNotIn("images", preview)
        self.c.update(photos=False)
        await self.save()
        await self.plan.tick(self.now)
        self.assertEqual(self.bot.await_args.args[0].media[1].media.data, buf.getvalue())

    def test_max_html_length(self):
        run = dict(text="A", marks="", url="https://example.org/" + "a"*1400)
        self.c.update(caption="AAA", rich=[run]*3)
        self.plan.validate(self.c)
        with self.assertRaisesRegex(ValueError, "4000"):
            self.plan.validate(dict(self.c, max="-123"))

    def test_longest_period(self):
        text = "а" * 995 + "{период}"
        with self.assertRaises(ValueError):
            self.plan.validate(dict(self.c, caption=text, rich=[dict(text=text, marks="", url="")]))

    async def test_max_file_only_to_upload_host(self):
        from bot.max_api import MaxAPIError, MaxClient

        session = MagicMock()
        client = MaxClient("test", session)
        client.request = AsyncMock(return_value={"url": "https://example.org/upload"})
        with self.assertRaises(MaxAPIError):
            await client.reading_attachment(b"image", FILES[0], False)
        session.post.assert_not_called()
        client.request.return_value = {"url": "https://fu.oneme.ru/api/upload.do"}
        response = session.post.return_value.__aenter__.return_value = MagicMock(status=200)
        response.json = AsyncMock(return_value={"token": "attachment"})
        attachment = await client.reading_attachment(b"image", FILES[0], False)
        self.assertEqual(attachment, {"type": "file", "payload": {"token": "attachment"}})
        self.assertFalse(session.post.call_args.kwargs["allow_redirects"])

    async def test_preview_and_off_switch(self):
        result = await self.plan.handle("reading-preview", 1, dict(config=self.c, revision=0), self.now)
        self.assertEqual(len(result["images"]), 3)
        self.assertFalse(self.plan.path.exists())
        await self.save()
        self.c["enabled"] = False
        await self.save(1)
        await self.plan.tick(self.now)
        self.bot.assert_not_awaited()

    async def test_reject_foreign_max(self):
        self.c.update(max="-123")
        self.registry.get_service.return_value = {"max_chat_id": -999}
        self.registry.is_super_admin.return_value = False
        with self.assertRaises(PermissionError):
            await self.save()
        self.client.request.assert_not_awaited()

    async def status(self):
        return (await self.plan.handle("reading-status", 1, {}, self.now))["release"]

    async def command(self, action, **kw):
        release = await self.status()
        body = dict(week=release["week"], serial=release["serial"], revision=self.plan.read()["revision"], confirm=True)
        body["routes"] = [row["dest"] for row in release["rows"]
                          if not row["locked"] and row["state"] not in ("sent", "pending")]
        return (await self.plan.handle(action, 1, {**body, **kw}, self.now))["release"]

    async def test_reschedule_old_failed_and_sent(self):
        self.now = self.now.replace(hour=7, minute=15)
        self.c.update(time="07:15")
        await self.save()
        old = self.plan.read()
        old["sent"]["2027-01-04"] = {"tg": "failed"}
        self.plan.store(old)
        self.c.update(time="07:30")
        await self.save(1)
        await self.plan.tick(self.now)
        self.bot.assert_not_awaited()
        await self.plan.tick(self.now.replace(minute=30))
        self.c.update(time="07:45", tg="-100123456788")
        await self.save(2)
        await ReadingPlan(self.root, self.registry, self.bot).tick(self.now.replace(minute=45))
        self.bot.assert_awaited_once()
        self.assertIsNone((await self.status())["action"])
        with self.assertRaises(ValueError):
            await self.command("reading-send")

    async def test_unknown_reconcile_and_explicit_retry(self):
        self.c.update(max="-123")
        await self.save()
        self.client.send_message.side_effect = [True, TimeoutError()]
        r = await self.command("reading-send")
        self.assertEqual(r["rows"][1]["confirmed"], 1)
        self.assertIsNone(r["action"])
        self.plan = ReadingPlan(self.root, self.registry, self.bot)
        await self.plan.tick(self.now)
        with self.assertRaises(ValueError):
            await self.command("reading-resolve", dest="max", received=0)
        r = await self.command("reading-resolve", dest="max", received=2)
        await self.plan.tick(self.now)
        self.assertEqual(self.client.send_message.await_count, 2)
        self.client.send_message.side_effect = [True]
        self.assertEqual(r["action"], "reading-retry")
        result = await self.command("reading-retry")
        self.assertEqual([x["state"] for x in result["rows"]], ["sent", "sent"])
        self.assertEqual(self.client.reading_attachment.await_count, 4)
        self.assertEqual(self.client.reading_attachment.await_args.args[1], FILES[2])
        self.assertEqual(self.client.send_message.await_args.args[1], "")
        self.bot.assert_awaited_once()
        self.assertEqual(self.plan.read()["config"], self.c)

    async def test_rejection_preflight_and_retry(self):
        from aiogram.exceptions import TelegramForbiddenError
        from bot.posters.recipient import RecipientError

        self.c.update(enabled=False)
        await self.save()
        self.resolve.side_effect = RecipientError("Дайте боту право публикации.")
        r = await self.command("reading-send")
        self.bot.assert_not_awaited()
        self.assertEqual(r["rows"][0]["state"], "failed")
        self.assertEqual(r["history"][0]["stage"], "Права бота")
        self.resolve.side_effect = None
        self.bot.side_effect = TelegramForbiddenError(method=MagicMock(), message="secret")
        r = await self.command("reading-retry")
        self.assertEqual(r["rows"][0]["state"], "rejected")
        self.assertNotIn("secret", str(r))
        self.bot.side_effect = None
        r = await self.command("reading-retry")
        self.assertEqual(r["rows"][0]["state"], "sent")
        self.assertFalse(self.plan.read()["config"]["enabled"])

    async def test_retry_after(self):
        from aiogram.exceptions import TelegramRetryAfter

        await self.save()
        self.bot.side_effect = [TelegramRetryAfter(method=MagicMock(), message="limit", retry_after=121), [1, 2, 3]]
        await self.plan.tick(self.now)
        self.assertIsNone((await self.status())["action"])
        await self.plan.tick(self.now + timedelta(seconds=120))
        self.bot.assert_awaited_once()
        await self.plan.tick(self.now + timedelta(seconds=121))
        self.assertEqual(self.bot.await_count, 2)
        self.bot.send_message.assert_not_awaited()

    async def test_busy_and_crash(self):
        await self.save()
        started = asyncio.Event()

        async def hold(album):
            started.set()
            await asyncio.Event().wait()

        self.bot.side_effect = hold
        sending = asyncio.create_task(self.command("reading-send"))
        await asyncio.wait_for(started.wait(), 2)
        self.assertTrue((await self.status())["busy"])
        await self.plan.tick(self.now)
        with self.assertRaises(ValueError):
            await self.command("reading-send")
        sending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await sending
        self.plan = ReadingPlan(self.root, self.registry, self.bot)
        await self.plan.tick(self.now)
        self.assertEqual((await self.status())["rows"][0]["state"], "pending")
        await self.command("reading-resolve", dest="tg", received=3)
        await self.plan.tick(self.now)
        self.bot.assert_awaited_once()

    async def test_stale_confirmation_and_midnight(self):
        self.now = self.now.replace(hour=23, minute=59)
        self.c.update(time="23:59")
        await self.save()
        for change in (dict(week="2026-12-28"), dict(confirm=False), dict(serial=1), dict(revision=0)):
            with self.assertRaises(ValueError):
                await self.command("reading-send", **change)
        self.fetch.side_effect = TimeoutError
        await self.plan.tick(self.now)
        self.fetch.side_effect = None
        await self.plan.tick(self.now + timedelta(minutes=1))
        self.fetch.assert_awaited_once()
        self.bot.assert_not_awaited()
        self.now = datetime(2026, 12, 31, 23, 59, tzinfo=MOSCOW)
        self.assertEqual((await self.status())["week"], "2027-01-04")
        self.now += timedelta(minutes=1)
        self.assertEqual((await self.status())["week"], "2027-01-04")

    async def test_confirmation_does_not_expand_after_limit(self):
        from aiogram.exceptions import TelegramRetryAfter
        from bot.max_api import MaxHTTPError

        self.c.update(max="-123", enabled=False)
        await self.save()
        self.bot.side_effect = TelegramRetryAfter(method=MagicMock(), message="limit", retry_after=60)
        self.client.send_message.side_effect = MaxHTTPError(403)
        result = await self.command("reading-send")
        self.assertTrue(result["rows"][0]["locked"])
        self.assertEqual(result["rows"][1]["state"], "rejected")
        self.now += timedelta(minutes=2)
        with self.assertRaisesRegex(ValueError, "получателей"):
            await self.command("reading-retry", routes=["max"])
        self.bot.assert_awaited_once()
        self.client.send_message.assert_awaited_once()

    async def test_legacy_receipts(self):
        self.c.update(max="-123")
        await self.save()
        state = self.plan.read()
        state["sent"]["2027-01-04"] = {"tg": "sent", "max": "pending"}
        self.plan.store(state)
        await self.plan.tick(self.now)
        self.fetch.assert_not_awaited()
        self.c.update(max="-124")
        self.client.request.return_value["chat_id"] = -124
        await self.save(1)
        self.assertTrue((await self.status())["rows"][1]["locked"])
        with self.assertRaises(ValueError):
            await self.command("reading-resolve", dest="max", received=0)
        self.c.update(max="-123")
        self.client.request.return_value["chat_id"] = -123
        await self.save(2)
        await self.command("reading-resolve", dest="max", received=3)
        self.assertIsNone((await self.status())["action"])
        self.bot.assert_not_awaited()
        self.client.send_message.assert_not_awaited()

    async def test_restart_before_send(self):
        self.c.update(max="-123")
        await self.save()
        self.fetch.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.plan.tick(self.now)
        self.fetch.side_effect = None
        self.client.request.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await ReadingPlan(self.root, self.registry, self.bot).tick(self.now + timedelta(seconds=30))
        self.client.request.side_effect = None
        await ReadingPlan(self.root, self.registry, self.bot).tick(self.now + timedelta(minutes=1))
        self.bot.assert_awaited_once()
        self.assertEqual(self.client.send_message.await_count, 3)
        self.assertEqual(self.plan.read()["sent"]["2027-01-04"], dict(tg="sent", max="sent"))

    async def test_manual_preflight_after_interrupted_download(self):
        await self.save()
        self.fetch.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.plan.tick(self.now)
        self.plan = ReadingPlan(self.root, self.registry, self.bot)
        self.fetch.side_effect = TimeoutError
        await self.command("reading-send")
        self.fetch.side_effect = None
        await self.plan.tick(self.now + timedelta(minutes=1))
        self.bot.assert_awaited_once()
        self.assertEqual(self.plan.read()["sent"]["2027-01-04"]["tg"], "sent")

    async def test_repeated_interruptions_are_bounded(self):
        await self.save()
        self.fetch.side_effect = asyncio.CancelledError
        for i in range(3):
            with self.assertRaises(asyncio.CancelledError):
                await ReadingPlan(self.root, self.registry, self.bot).tick(self.now + timedelta(minutes=i))
        for i in (3, 4):
            await ReadingPlan(self.root, self.registry, self.bot).tick(self.now + timedelta(minutes=i))
        self.assertEqual(self.fetch.await_count, 3)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual((await self.status())["action"], "reading-retry")

    async def test_retry_after_spans_week_boundary(self):
        from aiogram.exceptions import TelegramRetryAfter

        self.now = self.now.replace(hour=23, minute=59)
        self.c.update(day=0, time="00:00")
        await self.save()
        self.bot.side_effect = [TelegramRetryAfter(method=MagicMock(), message="limit", retry_after=121), [1, 2, 3]]
        await self.command("reading-send")
        self.now += timedelta(minutes=1)
        self.plan = ReadingPlan(self.root, self.registry, self.bot)
        self.assertIsNone((await self.status())["action"])
        await self.plan.tick(self.now)
        self.bot.assert_awaited_once()
        await self.plan.tick(self.now + timedelta(seconds=61))
        self.assertEqual(self.bot.await_count, 2)

    async def test_manual_preflight_does_not_cancel_scheduled_retry(self):
        self.c.update(max="-123")
        await self.save()
        self.client.send_message.side_effect = TimeoutError
        self.resolve.side_effect = TimeoutError
        await self.plan.tick(self.now)
        await self.command("reading-resolve", dest="max", received=0)
        self.fetch.side_effect = TimeoutError
        await self.command("reading-retry")
        self.fetch.side_effect = self.resolve.side_effect = None
        await self.plan.tick(self.now + timedelta(seconds=59))
        self.bot.assert_not_awaited()
        await ReadingPlan(self.root, self.registry, self.bot).tick(self.now + timedelta(minutes=1))
        self.bot.assert_awaited_once()
        self.client.send_message.assert_awaited_once()
        self.assertEqual(self.plan.read()["sent"]["2027-01-04"], dict(tg="sent", max="blocked"))

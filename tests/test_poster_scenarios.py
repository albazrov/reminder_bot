"""Offline publication scenarios. Capture requests after aiogram builds them."""
import asyncio
import tempfile
import unittest
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from aiogram import Bot
from aiogram.methods import SendDocument, SendMediaGroup, SendPhoto
from aiogram.types import InputMediaDocument, InputMediaPhoto
from PIL import Image

from bot.posters.controls import controls
from bot.posters.options import upgrade
from bot.posters.reading import reading_album
from bot.posters.runtime import DEFAULT, MOSCOW, Publisher


def png(color):
    data = BytesIO()
    Image.new("RGB", (16, 16), color).save(data, "PNG")
    return data.getvalue()


class OfflineTelegram(unittest.IsolatedAsyncioTestCase):
    if not hasattr(unittest.TestCase, "enterContext"):
        def enterContext(self, context):
            result = context.__enter__()
            self.addCleanup(context.__exit__, None, None, None)
            return result

    def setUp(self):
        self.outbox = []
        session = AsyncMock()

        async def capture(bot, method, **kwargs):
            self.outbox.append(method)

        session.side_effect = capture
        self.bot = Bot("123456:offline", session=session)


class ScheduleScenario(OfflineTelegram):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.registry = Mock()
        self.registry.list_services.return_value = []
        self.registry.service_admin_display_names.return_value = {1: "Анна"}
        self.pub = Publisher(self.root, self.registry, self.bot)
        self.due = datetime(2027, 1, 1, 18, tzinfo=MOSCOW)
        clock = self.enterContext(patch("bot.posters.controls.datetime"))
        clock.now.return_value = self.due - timedelta(days=1)
        clock.fromisoformat = datetime.fromisoformat
        for module in ("controls", "delivery"):
            self.enterContext(patch(f"bot.posters.{module}.check_route", return_value="Канал"))
        self.enterContext(patch("bot.posters.runtime.schedule", return_value={
            date(2027, 1, 10): [], date(2027, 2, 7): [],
        }))
        self.images = {"tg": png("blue"), "slide": png("green")}
        self.enterContext(patch("bot.posters.runtime.poster_images", return_value=self.images))

    async def configure(self, document, *, send=True, mixed=False, total=1):
        config = upgrade(dict(DEFAULT, paused=False, disk=False, tg=True,
                              cid="-1001234567890", sendAs=int(document)))
        config["weeks"] = 1
        config["routes"][0]["topic"] = 45
        for i in range(1, total):
            config["routes"].append(dict(cid=config["cid"], topic=45+i))
        if mixed:
            config["routes"].append(dict(cid=config["cid"], topic=46, sendAs=1))
        state = self.pub.read()
        self.pub.app_url = "https://example.org/reports/app"
        preview = await controls(self.pub, state, 1, "draft", {"config": config})
        self.assertTrue(preview["askPreview"])
        await controls(self.pub, state, 1, "configure", {
            **({"sendPreview": True} if send else {}),
            "config": config, "fingerprint": preview["fingerprint"],
        })
        self.assertEqual(self.outbox, [])
        await self.pub.tick(self.due - timedelta(days=1))
        if not send:
            self.assertFalse(self.outbox)
            return
        self.assertEqual([m.chat_id for m in self.outbox], [1, 1])
        self.assertIsNone(self.outbox[0].reply_markup)
        buttons = self.outbox[1].reply_markup.inline_keyboard[0]
        self.assertEqual([b.text for b in buttons], ["Одобрить", "Исправить"])
        self.assertIn("page=poster", buttons[1].web_app.url)
        self.assertTrue(all(isinstance(m, SendPhoto) for m in self.outbox))
        self.outbox.clear()
        return preview["fingerprint"]

    async def publish(self, document):
        fingerprint = await self.configure(document)
        await controls(self.pub, self.pub.read(), 1, "approve", {"fingerprint": fingerprint})
        await self.pub.tick(self.due - timedelta(minutes=1))
        self.assertEqual(self.outbox, [])
        await self.pub.tick(self.due)
        message, = self.outbox
        self.assertIsInstance(message, SendDocument if document else SendPhoto)
        self.assertEqual((message.chat_id, message.message_thread_id), (-1001234567890, 45))
        self.assertEqual(message.caption, "Расписание собраний · 10 января — 7 февраля")
        file = message.document if document else message.photo
        self.assertEqual(file.filename, "Собрание_2027-01-10_1x1.png")
        self.assertEqual(file.data, self.images["tg"])
        restarted = Publisher(self.root, self.registry, self.bot)
        await restarted.tick(self.due + timedelta(minutes=30))
        self.assertEqual(self.outbox, [message])

    async def test_pause_migrated_routes_without_telegram(self):
        await self.configure(True)
        state = self.pub.read()
        c = dict(state["config"], paused=True)
        c["routes"] = [dict(row, sendAs=1) for row in c["routes"]]
        with patch("bot.posters.controls.check_route", side_effect=AssertionError):
            await controls(self.pub, state, 1, "configure", {"config": c})
        self.assertTrue(self.pub.read()["config"]["paused"])

    async def test_mixed_formats_in_two_topics(self):
        fingerprint = await self.configure(False, mixed=True)
        await controls(self.pub, self.pub.read(), 1, "approve", {"fingerprint": fingerprint})
        await self.pub.tick(self.due)
        await Publisher(self.root, self.registry, self.bot).tick(self.due + timedelta(minutes=2))
        self.assertEqual([(type(m), m.message_thread_id) for m in self.outbox],
                         [(SendPhoto, 45), (SendDocument, 46)])

    async def test_scheduled_document(self):
        await self.publish(True)

    async def test_scheduled_photo(self):
        await self.publish(False)

    async def test_changed_image_requires_fresh_approval(self):
        fingerprint = await self.configure(False)
        await controls(self.pub, self.pub.read(), 1, "approve", {"fingerprint": fingerprint})
        self.images["tg"] = png("red")
        await self.pub.tick(self.due - timedelta(minutes=10))
        self.assertEqual([m.chat_id for m in self.outbox], [1, 1])
        self.outbox.clear()
        await self.pub.tick(self.due)
        self.assertEqual(len(self.outbox), 1)
        self.assertIn("нет одобрения", self.outbox[0].text)

    async def test_unapproved_release_stays_private(self):
        await self.configure(False)
        await self.pub.tick(self.due)
        self.assertEqual(len(self.outbox), 1)
        self.assertIn("нет одобрения", self.outbox[0].text)
        self.assertEqual(self.outbox[0].chat_id, 1)
        await self.pub.tick(self.due + timedelta(minutes=16))
        self.assertEqual(len(self.outbox), 1)


    async def test_skip_default_survives_restart_and_expires(self):
        await self.configure(False, send=False)
        pub = Publisher(self.root, self.registry, self.bot)
        await pub.tick(self.due - timedelta(minutes=10))
        await pub.tick(self.due)
        self.assertEqual(len(self.outbox), 1)
        self.outbox.clear()
        await pub.tick(self.due + timedelta(days=6))
        self.assertEqual(len(self.outbox), 2)

    async def test_resave_and_double_approval(self):
        from bot.posters.preview import approve_card
        fingerprint = await self.configure(False)
        state = self.pub.read()
        key = state["preview_card"]["key"]
        state["preview_card"]["users"].append(2)
        await controls(self.pub, state, 1, "configure", {"fingerprint": fingerprint})
        with patch("bot.posters.preview.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.due - timedelta(minutes=5)
            answers = await asyncio.gather(*(approve_card(self.pub, uid, key) for uid in (1, 2)))
            self.assertIn("Одобрено", answers[0])
            self.assertIn("Уже одобрено · Анна", answers[1])
            await controls(self.pub, self.pub.read(), 1, "configure", {"fingerprint": fingerprint})
            restarted = Publisher(self.root, self.registry, self.bot)
            current = await controls(restarted, restarted.read(), 1, "settings", {})
            self.assertTrue(current["approved"])
            self.assertEqual(current["approvalAuthor"], "Анна")
            self.assertEqual(sum(row["text"].startswith("Выпуск одобрен") for row in current["history"]), 1)
            await restarted.tick(self.due)
            await restarted.tick(self.due + timedelta(minutes=20))
            self.assertEqual(len(self.outbox), 1)

    async def test_resave_after_loss_of_admin_rights(self):
        version = await self.configure(False)
        def require(uid, service):
            if uid == 1:
                raise PermissionError
        self.registry.require_active_service_editor.side_effect = require
        await controls(self.pub, self.pub.read(), 2, "configure", {"fingerprint": version})
        self.assertEqual(self.pub.read()["actor"], 2)
        await self.pub.tick(self.due)
        self.assertEqual([msg.chat_id for msg in self.outbox], [2])

    async def test_changed_settings_cancel_old_card(self):
        from bot.posters.preview import approve_card
        await self.configure(False)
        state = self.pub.read()
        key = state["preview_card"]["key"]
        config = dict(state["config"], time="19:00")
        draft = await controls(self.pub, state, 1, "draft", {"config": config})
        self.assertTrue(draft["stalePreview"])
        await controls(self.pub, state, 1, "configure", dict(config=config, fingerprint=draft["fingerprint"]))
        self.assertIn("изменился", await approve_card(self.pub, 1, key))
        self.assertFalse(self.pub.read()["approvals"])

    async def test_concurrent_personal_approval(self):
        from bot.posters.preview import approve_card
        await self.configure(True)
        key = self.pub.read()["preview_card"]["key"]
        with patch("bot.posters.preview.datetime") as clock:
            clock.now.return_value = self.due - timedelta(minutes=5)
            clock.fromisoformat = datetime.fromisoformat
            response = await asyncio.gather(*(approve_card(self.pub, 1, key) for _ in range(2)))
            self.assertTrue(response[0].startswith("Одобрено"))
            self.assertIn("Уже одобрено · Анна", response[1])
            self.assertFalse(self.outbox)
            self.assertIn("изменился", await approve_card(self.pub, 2, key))
            self.images["tg"] = png("red")
            self.assertIn("изменился", await approve_card(self.pub, 1, key))
            clock.now.return_value = self.due
            self.assertIn("прошёл", await approve_card(self.pub, 1, key))

    async def test_private_approval_transfers_delivery_to_authorized_admin(self):
        from bot.posters.preview import approve_card
        await self.configure(True)
        state = self.pub.read()
        state["preview_card"]["users"].append(2)
        self.pub.store(state, "Подготовлено")
        def require(uid, service):
            if uid != 2:
                raise PermissionError
        self.registry.require_active_service_editor.side_effect = require
        with patch("bot.posters.preview.datetime") as clock:
            clock.now.return_value = self.due - timedelta(minutes=5)
            clock.fromisoformat = datetime.fromisoformat
            key = state["preview_card"]["key"]
            self.assertIn("Одобрено", await approve_card(self.pub, 2, key))
        self.assertEqual(self.pub.read()["actor"], 2)
        await self.pub.tick(self.due)
        self.assertEqual(len(self.outbox), 1)

    async def test_retry_previous_during_next_preview(self):
        state = self.pub.read()
        c = upgrade(dict(DEFAULT, day=0, lead=48, paused=False, disk=False, tg=True, cid="-1001"))
        key = "tg:-1001:0"
        state.update(config=c, anchor=self.due.isoformat(), actor=1,
                     deliveries={"2027-01-10": {key: "rejected"}})
        with patch("bot.posters.controls.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2027, 1, 9, 19, tzinfo=MOSCOW)
            upcoming = await controls(self.pub, state, 1, "settings", {})
            self.assertEqual(upcoming["start"], "2027-01-17")
            self.assertEqual(upcoming["retryStart"], "2027-01-10")
            args = dict(retryStart=upcoming["retryStart"])
            current = await controls(self.pub, state, 1, "draft", args)
            self.assertEqual(current["start"], "2027-01-10")
            self.assertTrue(current["rejected"])
            with self.assertRaises(ValueError):
                await controls(self.pub, state, 1, "approve", dict(args, fingerprint=upcoming["fingerprint"]))
            await controls(self.pub, state, 1, "approve", dict(args, fingerprint=current["fingerprint"]))
            self.assertNotIn(key, state["deliveries"]["2027-01-10"])
            self.assertNotIn("2027-01-17", state["approvals"])
            with self.assertRaises(ValueError):
                await controls(self.pub, state, 1, "approve", dict(args, fingerprint=current["fingerprint"]))

    async def test_rescheduled_approval_only_reopens_rejected(self):
        from bot.posters.preview import approve_card
        await self.configure(False, total=3)
        state = self.pub.read()
        keys = [f"tg:-1001234567890:{i}" for i in range(45, 48)]
        state["deliveries"] = {"2027-01-10": dict(zip(keys, ["rejected", "sent", "pending"]))}
        self.pub.store(state, "Перенос")
        with patch("bot.posters.preview.datetime") as clock:
            clock.now.return_value = self.due - timedelta(minutes=5)
            clock.fromisoformat = datetime.fromisoformat
            await approve_card(self.pub, 1, state["preview_card"]["key"])
        await self.pub.tick(self.due)
        self.assertEqual([m.message_thread_id for m in self.outbox], [45])
        slot = self.pub.read()["deliveries"]["2027-01-10"]
        self.assertEqual([slot[k] for k in keys], ["sent", "sent", "pending"])

    async def test_twenty_route_approval_checks_every_destination(self):
        from bot.posters.preview import approve_card
        from bot.posters.recipient import RecipientError
        await self.configure(False, total=20)
        key = self.pub.read()["preview_card"]["key"]
        active = peak = 0
        checked = []
        async def verify(bot, row, actor, config):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            await asyncio.sleep(0)
            active -= 1
            checked.append(row["topic"])
            if row["topic"] == 64 and len(checked) <= 20:
                raise RecipientError("нет прав")
        with patch("bot.posters.preview.datetime") as clock, patch(
                "bot.posters.delivery.check_route", side_effect=verify):
            clock.now.return_value = self.due - timedelta(minutes=5)
            clock.fromisoformat = datetime.fromisoformat
            with self.assertRaises(RecipientError):
                await approve_card(self.pub, 1, key)
            self.assertFalse(self.pub.read()["approvals"])
            self.assertIn("Одобрено", await approve_card(self.pub, 1, key))
        self.assertCountEqual(checked, list(range(45, 65)) * 2)
        self.assertTrue(1 < peak <= 5)

    async def test_partial_preview_not_approvable(self):
        from bot.posters.preview import notify
        from bot.posters.runtime import build
        await self.configure(False)
        state = self.pub.read()
        state["config"]["mode"] = 1
        prepared = build(self.root, self.registry, state["config"], self.due, self.due)
        bot = AsyncMock()
        self.pub.bot = bot
        bot.send_photo.side_effect = [None, TimeoutError, None, None]
        self.assertTrue(await notify(self.pub, state, prepared, [1, 2]))
        self.assertEqual(state["preview_card"]["users"], [2])
        markup = bot.send_photo.await_args.kwargs["reply_markup"]
        self.assertEqual([b.text for b in markup.inline_keyboard[0]], ["Исправить"])


class ReadingScenario(OfflineTelegram):
    def setUp(self):
        super().setUp()
        self.files = {"Облака.png": png("blue"), "Тёмный.png": png("black"),
                      "Светлый.png": png("white")}

    async def submit(self, photos=False):
        request = reading_album(-1001234567890, self.files, "4–10 января 2027", as_photos=photos)
        await self.bot(request)

    async def test_single_album_in_both_modes(self):
        for photos, kind in [(False, InputMediaDocument), (True, InputMediaPhoto)]:
            with self.subTest(photos=photos):
                self.outbox.clear()
                await self.submit(photos)
                request, = self.outbox
                self.assertIsInstance(request, SendMediaGroup)
                self.assertEqual(request.chat_id, -1001234567890)
                self.assertTrue(all(isinstance(item, kind) for item in request.media))
                self.assertEqual([item.caption for item in request.media],
                                 ["План чтения · 4–10 января 2027", None, None])
                names = ["Светлый.png", "Тёмный.png", "Облака.png"]
                self.assertEqual([(item.media.filename, item.media.data) for item in request.media],
                                 [(name, self.files[name]) for name in names])

    async def test_incomplete_or_corrupt_album_never_sent(self):
        for name in list(self.files):
            for bad in [None, b"", b"invalid"]:
                with self.subTest(name=name, bad=bad), patch.dict(self.files):
                    if bad is None:
                        del self.files[name]
                    else:
                        self.files[name] = bad
                    with self.assertRaisesRegex(ValueError, name):
                        await self.submit()
                    self.assertEqual(self.outbox, [])


class ReadingArchive(unittest.TestCase):
    def test_calendar_matches_first_and_last_week(self):
        from scripts.check_reading_year import weeks

        folders = list(weeks(2027))
        self.assertEqual(len(folders), 53)
        self.assertEqual(folders[:2], ["01 нед 28.12-03.01", "02 нед 04.01-10.01"])
        self.assertEqual(folders[-1], "53 нед 27.12-31.12")

    def test_incomplete_folder_fails(self):
        from scripts.check_reading_year import check_folder

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "Светлый.png").write_bytes(png("white"))
            (folder / "Тёмный.png").write_bytes(png("black"))
            with self.assertRaisesRegex(ValueError, "Облака.png"):
                check_folder(folder)


class Dispatch(unittest.IsolatedAsyncioTestCase):
    async def test_long_request_does_not_resend(self):
        import os
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from bot.posters.web import install
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, REMINDER_POSTER_ROOT=str(root)))
        self.enterContext(patch("bot.report_server.telegram_actor", return_value=7))
        app = web.Application()
        pub = install(app, Mock(), AsyncMock(), "test")
        gate = asyncio.Event()

        async def slow(publisher, state, actor, action, data):
            await gate.wait()
            state["manual"] = {"results": {"tg:1": "sent"}}
            if data["operation"].startswith("c"):
                state["manual"]["results"]["disk:path"] = "superseded"

        job = self.enterContext(patch("bot.posters.web.controls", side_effect=slow))
        async with TestClient(TestServer(app)) as client:
            async def post(action, key="b"):
                response = await client.post("/reports/posters?action=" + action,
                                             json=dict(operation=key*32, revision=pub.read()["revision"], command="now"))
                return (await response.json())["outcome"]
            self.assertEqual(await post("dispatch"), "running")
            self.assertEqual(await post("dispatch"), "running")
            self.assertEqual(await post("progress"), "running")
            gate.set()
            await asyncio.sleep(0)
            self.assertEqual(await post("progress"), "done")
            self.assertEqual(await post("dispatch"), "done")
            job.assert_awaited_once()
            self.assertEqual(pub.read()["manual"]["outcome"], "done")
            self.assertEqual(await post("dispatch", "c"), "running")
            await asyncio.sleep(0)
            self.assertEqual(await post("progress", "c"), "partial")

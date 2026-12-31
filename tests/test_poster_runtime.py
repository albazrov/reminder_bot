import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from bot.posters.runtime import DEFAULT, MOSCOW, Publisher, occurrence


class TestPublisher(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = datetime(2027, 1, 8, 18, tzinfo=MOSCOW)
        self.anchor = self.now - timedelta(days=2)
        self.c = dict(DEFAULT, paused=False, tg=True, cid="-1001234567890")
        self.registry = Mock()
        self.bot = AsyncMock()
        self.publisher = Publisher(self.root, self.registry, self.bot)
        self.publisher.channel = AsyncMock(return_value="Канал")
        self.publisher.store(dict(config=self.c, actor=1, anchor=self.anchor.isoformat(),
                                  revision=0, log=[], approved="a"), "Одобрено")

    def test_calendar(self):
        for frequency, delta in [(0, 7), (1, 14)]:
            config = dict(self.c, freq=frequency)
            release = occurrence(config, self.now, self.anchor)
            self.assertEqual(release.publish_at, self.now)
            self.assertEqual(release.start.isoformat(), "2027-01-10")
            self.assertEqual(release.prepare_at, self.now-timedelta(days=1))
            self.assertEqual(occurrence(config, self.now+timedelta(days=2), self.anchor).publish_at,
                             self.now+timedelta(days=delta))

    def test_invalid_settings(self):
        for bad in (dict(count=True), dict(count=0), dict(folder="../"), dict(cid="1234"), dict(day=-1)):
            with self.assertRaises(ValueError):
                occurrence({**self.c, **bad}, self.now, self.anchor)

    async def test_changed_schedule_updates_only_disk(self):
        release = occurrence(self.c, self.now, self.anchor)
        (self.root/"yandex").write_text("mock")
        disk = AsyncMock()
        disk.destination.return_value="/Служение/file.png"
        with patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(self.root)), patch(
            "bot.posters.runtime.Disk", return_value=disk
        ), patch("bot.posters.runtime.build") as build:
            def data(version):
                return release, {"16x9":"/Служение/file.png"}, {"tg":b"tg", "slide":version.encode()}, version, "Период"
            build.return_value = data("a")
            await self.publisher.tick(self.now-timedelta(hours=24))
            disk.publish.assert_not_called()
            self.assertEqual(self.bot.send_photo.await_count, 2)
            await self.publisher.tick(self.now)
            await self.publisher.tick(self.now+timedelta(minutes=15))
            disk.publish.assert_awaited_once_with("/Служение/file.png", b"a", True)
            build.return_value = data("b")
            await self.publisher.tick(self.now+timedelta(minutes=30))
            disk.publish.assert_awaited_with("/Служение/file.png", b"b", True)
            channels = [call for call in self.bot.send_photo.await_args_list if call.kwargs.get("chat_id")]
            self.assertEqual(len(channels), 1)

    async def test_no_access_no_delivery(self):
        self.registry.require_active_service_editor.side_effect = PermissionError
        with self.assertRaises(PermissionError):
            await self.publisher.tick(self.now)
        self.bot.send_photo.assert_not_called()

    async def test_disk_failure_does_not_duplicate_telegram(self):
        release = occurrence(self.c, self.now, self.anchor)
        (self.root/"yandex").write_text("mock")
        disk = AsyncMock()
        disk.destination.return_value="/Служение/file.png"
        disk.publish.side_effect = [TimeoutError, "uploaded"]
        with patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(self.root)), patch(
            "bot.posters.runtime.Disk", return_value=disk
        ), patch("bot.posters.runtime.build", return_value=(
            release, {"16x9":"/file.png"}, {"tg": b"tg", "slide": b"slide"}, "a", "Период"
        )):
            await self.publisher.tick(self.now)
            self.assertEqual(self.publisher.read()["failed"], "a")
            await self.publisher.tick(self.now+timedelta(minutes=15))
            self.assertIsNone(self.publisher.read()["failed"])
            self.assertEqual(disk.publish.await_count, 2)
            self.assertEqual(len([c for c in self.bot.send_photo.await_args_list if c.kwargs.get("chat_id")]), 1)

    def test_preview_before_previous_window_closes(self):
        c = dict(self.c, day=0, lead=48)
        anchor = self.now - timedelta(days=4)
        now = self.now + timedelta(days=1)
        self.assertEqual(occurrence(c, now, anchor).prepare_at, now)
        self.assertEqual(occurrence(c, now, anchor, delivery=True).publish_at, anchor)

    async def test_changed_before_first_send_requires_new_approval(self):
        release = occurrence(self.c, self.now, self.anchor)
        (self.root/"yandex").write_text("mock")
        with patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(self.root)), patch(
            "bot.posters.runtime.Disk", return_value=AsyncMock()
        ) as disk, patch("bot.posters.runtime.build", return_value=(
            release, {"16x9":"/file.png"}, {"tg": b"tg", "slide": b"slide"}, "changed", "Период"
        )):
            await self.publisher.tick(self.now)
            disk.assert_not_called()
            self.assertFalse(any(c for c in self.bot.send_photo.await_args_list if c.kwargs.get("chat_id")))

    async def test_rejection_can_be_reapproved_but_timeout_cannot_duplicate(self):
        from aiogram.exceptions import TelegramBadRequest
        state = self.publisher.read()
        state.update(preview="a", disk="a")
        self.publisher.store(state,"Готово")
        release = occurrence(self.c, self.now, self.anchor)
        self.bot.send_photo.side_effect = [TelegramBadRequest(method=Mock(),message="denied"),TimeoutError]
        with patch("bot.posters.runtime.build", return_value=(
            release, {}, {"tg": b"tg"}, "a", "Период"
        )):
            await self.publisher.tick(self.now)
            state = self.publisher.read()
            self.assertEqual(state["rejected"],"a")
            self.assertFalse(state["sent"])
            state["rejected"] = None
            self.publisher.store(state,"Одобрено")
            await self.publisher.tick(self.now+timedelta(minutes=15))
            await self.publisher.tick(self.now+timedelta(minutes=30))
            self.assertEqual(self.bot.send_photo.await_count,2)
            self.assertEqual(self.publisher.read()["sent"][release.start.isoformat()],"pending")

    async def test_group_permissions_revoked_and_restored_before_retry(self):
        from bot.posters.recipient import RecipientError

        state = self.publisher.read()
        state.update(preview="a", disk="a")
        self.publisher.store(state, "Готово")
        release = occurrence(self.c, self.now, self.anchor)
        self.publisher.channel.side_effect = [RecipientError("Нет права отправлять фото"), "Команда · Группа"]
        with patch("bot.posters.runtime.build", return_value=(release, {}, {"tg": b"tg"}, "a", "Период")):
            await self.publisher.tick(self.now)
            self.publisher.channel.assert_awaited_once_with(self.c["cid"], 1, 0)
            self.bot.send_photo.assert_not_called()
            self.assertIn("Нет права", self.publisher.read()["log"][0])
            await self.publisher.tick(self.now + timedelta(minutes=15))
            self.bot.send_photo.assert_awaited_once()
            self.assertEqual(self.bot.send_photo.await_args.kwargs["chat_id"], int(self.c["cid"]))
            self.assertNotIn("tg_error", self.publisher.read())

    async def test_last_retry_before_sunday_cutoff(self):
        from bot.posters.recipient import RecipientError

        state = self.publisher.read()
        state.update(preview="a", disk="a")
        self.publisher.store(state, "Готово")
        release = occurrence(self.c, self.now, self.anchor)
        self.publisher.channel.side_effect = [RecipientError("Тайм-аут"), "Команда · Группа"]
        with patch("bot.posters.runtime.build", return_value=(release, {}, {"tg": b"tg"}, "a", "Период")):
            sunday = self.now + timedelta(hours=42)
            await self.publisher.tick(sunday - timedelta(minutes=8))
            await self.publisher.tick(sunday - timedelta(minutes=4))
            self.bot.send_photo.assert_not_called()
            await self.publisher.tick(sunday - timedelta(minutes=2))
            self.bot.send_photo.assert_awaited_once()

    async def test_migration_does_not_block_reapproved_destination(self):
        from aiogram.exceptions import TelegramMigrateToChat

        state = self.publisher.read()
        state.update(preview="a", disk="a")
        self.publisher.store(state, "Готово")
        release = occurrence(self.c, self.now, self.anchor)
        new_id = -1001234567891
        self.bot.send_photo.side_effect = [TelegramMigrateToChat(
            method=Mock(), message="migrated", migrate_to_chat_id=new_id), None]
        with patch("bot.posters.runtime.build", return_value=(release, {}, {"tg": b"tg"}, "a", "Период")):
            await self.publisher.tick(self.now)
            state = self.publisher.read()
            self.assertEqual(state["rejected"], "a")
            self.assertNotIn(release.start.isoformat(), state["sent"])
            state["config"]["cid"] = str(new_id)
            state.update(rejected=None, checked=None)
            self.publisher.store(state, "Одобрено")
            await self.publisher.tick(self.now + timedelta(minutes=1))
            self.assertEqual(self.bot.send_photo.await_args.kwargs["chat_id"], new_id)
            self.assertEqual(self.publisher.read()["sent"][release.start.isoformat()], "sent")

    async def test_same_lookup_failure_logged_once_per_release(self):
        from bot.posters.recipient import RecipientError

        state = self.publisher.read()
        state.update(preview="a", disk="a")
        state["config"]["mode"] = 1
        self.publisher.store(state, "Готово")
        self.publisher.channel.side_effect = RecipientError("Тайм-аут")
        for now in (self.now, self.now + timedelta(minutes=16), self.now + timedelta(weeks=1)):
            release = occurrence(state["config"], now, self.anchor)
            with patch("bot.posters.runtime.build", return_value=(release, {}, {"tg": b"tg"}, "a", "Период")):
                await self.publisher.tick(now)
        self.assertEqual(self.publisher.read()["log"].count("Telegram · Тайм-аут"), 2)

import hashlib
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

from bot.posters.weekly import Disk, due


class WeeklyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.release = due(datetime(2027, 1, 1, 15, tzinfo=timezone.utc))
        self.client = MagicMock()
        self.disk = Disk(self.client, "example")
        self.disk.api = AsyncMock()

    def test_calendar(self):
        self.assertEqual(self.release.start.isoformat(), "2027-01-03")
        self.assertIsNone(due(datetime(2027, 1, 1, 14, 59, tzinfo=timezone.utc)))
        self.assertIsNone(due(datetime(2027, 1, 3, 9, tzinfo=timezone.utc)))
        self.assertEqual(due(datetime(2027, 1, 2, 14, tzinfo=timezone.utc)), self.release)

    async def test_skip(self):
        self.disk.api.return_value = {"sha256": hashlib.sha256(b"test").hexdigest()}
        self.assertEqual(await self.disk.publish("/file", b"test", True), "already verified")
        self.client.put.assert_not_called()

    async def test_replace(self):
        old = dict(sha256="a"*64, size=5, mime_type="image/png", modified="2027-01-01T15:00:00Z")
        self.disk.folder = AsyncMock(return_value="/Архив")
        self.disk.api.side_effect = [old, None, {}, old, {"href":"https://up.yandex.net/test"},
                                     old, dict(sha256=hashlib.sha256(b"new").hexdigest(), size=3)]
        self.client.put.return_value.__aenter__.return_value.status = 201
        await self.disk.publish("/file.png", b"new", True)
        calls = self.disk.api.call_args_list
        self.assertEqual(calls[2].kwargs["endpoint"], "/copy")
        self.assertEqual(calls[2].kwargs["overwrite"], "false")
        self.assertEqual(calls[4].kwargs["overwrite"], "true")

    async def test_archive_mismatch_blocks_upload(self):
        old = dict(sha256="a"*64, size=5, mime_type="image/png", modified="2027-01-01T15:00:00Z")
        self.disk.folder = AsyncMock(return_value="/Архив")
        self.disk.api.side_effect = [old, dict(old, sha256="b"*64)]
        with self.assertRaises(RuntimeError):
            await self.disk.publish("/file.png", b"new", True)
        self.client.put.assert_not_called()

    async def test_upload(self):
        png = b"example"
        self.disk.api.side_effect = [None, {"href": "https://uploader.disk.yandex.net/x"},
                                     {"sha256": hashlib.sha256(png).hexdigest(), "size": len(png)}]
        self.client.put.return_value.__aenter__.return_value.status = 201
        self.assertEqual(await self.disk.publish("/file", png, True), "uploaded and verified")
        self.assertEqual(self.disk.api.call_args_list[1].kwargs["overwrite"], "false")
        self.assertNotIn("Authorization", self.client.put.call_args.kwargs["headers"])

    async def test_no_write_in_preview(self):
        self.disk.api.return_value = {"_embedded": {"items": [], "total": 0}}
        self.assertIsNone(await self.disk.destination(self.release, False, "Служение"))
        self.disk.api.assert_awaited_once()

    async def test_existing_short_date(self):
        self.disk.api.side_effect = [
            {"_embedded": {"items": [{"type": "dir", "name": name}], "total": 1}}
            for name in ("01 Январь 2027", "03.01.27", "Служение")]
        path = await self.disk.destination(self.release, True, "Служение")
        self.assertTrue(path.endswith("/01 Январь 2027/03.01.27/Служение/Собрание_2027-01-03_16x9.png"))

    async def test_create_missing(self):
        self.disk.api.side_effect = [{"_embedded": {"items": [], "total": 0}}, {}] * 3
        path = await self.disk.destination(self.release, True, "Служение")
        self.assertIn("/01 ЯНВАРЬ 2027/03.01.2027/Служение/", path)
        self.assertEqual(sum(call.kwargs.get("method") == "PUT" for call in self.disk.api.call_args_list), 3)

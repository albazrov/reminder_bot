"""Read-only, offline Disk protocol regression for 6711fb0, week 02."""
import base64
import json
import os
import tempfile
import unicodedata
import unittest
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from PIL import Image

from bot.posters import reading_service as service
from bot.posters.reading import FILES

FOLDER = "/TEST/ПЛАН ЧТЕНИЯ/2027/png/02 нед 04.01-10.01"
SECRET = "never-expose-me"
URL = "https://downloader.disk.yandex.ru/download?sig=" + SECRET


class Response:
    def __init__(self, status, value):
        self.headers = {}
        self.status = status
        self.value = value
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def json(self, **kwargs):
        return self.value

    async def iter_chunked(self, size):
        for i in range(0, len(self.value), size):
            yield self.value[i:i+size]


class ReadingDiagnostics(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "yandex").write_text(SECRET)
        self.enterContext(patch.dict(os.environ, REMINDER_BOT_ENV="test", CREDENTIALS_DIRECTORY=str(root)))
        self.plan = service.ReadingPlan(root, Mock(), AsyncMock())
        self.now = datetime(2027, 1, 3, 18, tzinfo=service.MOSCOW)
        self.config = self.plan.read()["config"]
        self.pause = self.enterContext(patch.object(service.asyncio, "sleep", new_callable=AsyncMock))
        self.paths = []
        self.failure = None
        self.href = URL
        self.status = 200
        self.folder = True
        self.metadata = False
        self.missing = set()
        buf = BytesIO()
        Image.new("RGB", (4, 8), "blue").save(buf, "PNG")
        self.data = buf.getvalue()
        client = self.enterContext(patch.object(service.aiohttp, "ClientSession"))
        self.session = session = client.return_value.__aenter__.return_value = Mock()
        session.request.side_effect = self.request
        session.get.side_effect = self.get

    def request(self, method, url, **kwargs):
        self.assertEqual(method, "GET")
        self.assertFalse(kwargs["allow_redirects"])
        parts = urlsplit(url)
        path, = parse_qs(parts.query)["path"]
        self.paths.append(path)
        if parts.path.endswith("/download"):
            if self.failure:
                if isinstance(self.failure, Exception):
                    raise self.failure
                return Response(self.failure, SECRET)
            if path in self.missing:
                return Response(404, SECRET)
            return Response(200, {"href": self.href})
        if path == FOLDER:
            return Response(200 if self.folder else 404, {"type": "dir"})
        return Response(200 if self.metadata else 404, {"type": "file"})

    def get(self, url, **kwargs):
        self.assertEqual(str(url), URL)
        self.assertEqual(kwargs, {"allow_redirects": False})
        return Response(self.status, self.data)

    async def preview(self):
        result = await self.plan.handle("reading-preview", 1, dict(config=self.config, revision=0), self.now)
        self.assertEqual(result["folder"], FOLDER)
        self.assertNotIn(SECRET, json.dumps(result))
        return result

    async def check_warning(self, message):
        result = await self.preview()
        self.assertNotIn("images", result)
        self.assertIn(message, result["warning"])

    async def test_exact_paths_and_recovery(self):
        self.failure = 404
        self.folder = False
        await self.check_warning("Папка недели")
        self.assertEqual(self.paths[-1], FOLDER)
        self.folder = True
        self.failure = None
        self.paths.clear()
        result = await self.preview()
        self.assertEqual(self.paths, [FOLDER + "/" + name for name in FILES])
        self.assertEqual(len(result["images"]), 3)
        for value in result["images"]:
            with Image.open(BytesIO(base64.b64decode(value))) as image:
                image.load()
                self.assertEqual(image.format, "JPEG")
        self.plan.bot.assert_not_called()

    async def test_missing_and_decomposed_filename(self):
        path = FOLDER + "/Тёмный.png"
        self.missing = {path, unicodedata.normalize("NFD", path)}
        await self.check_warning("Нет файла «Тёмный.png»")
        self.missing = {path}
        self.assertEqual(len((await self.preview())["images"]), 3)
        self.assertIn(unicodedata.normalize("NFD", path), self.paths)
        self.metadata = True
        await self.check_warning("Не удалось скачать")

    async def test_transport(self):
        for failure, expected in [(401, "401"), (403, "403"), (429, "429"),
                                  (TimeoutError(SECRET), "время ожидания"), (503, "скачивания")]:
            with self.subTest(failure=failure):
                self.failure = failure
                await self.check_warning(expected)
        self.failure = None
        for address in ("http://disk.yandex.ru/a", "https://not-yandex.ru/a", "https://user@disk.yandex.ru/a"):
            self.href = address
            await self.check_warning("Недопустимый адрес")
        self.href = URL
        self.status = 302
        await self.check_warning("HTTP 302")
        self.status = 200
        self.data = b"x" * (10 * 1024**2 + 1)
        await self.check_warning("10 МБ")
        self.data = b"invalid"
        await self.check_warning("повреждённый PNG")

    async def test_safe_correlation(self):
        with self.assertLogs(service.LOG, "ERROR") as logs:
            self.failure = RuntimeError(URL)
            result = await self.preview()
            code = result["warning"].split()[-1].strip(".")
            self.assertRegex(code, "^[a-f0-9]{10}$")
            self.failure = None
            with patch.object(service, "thumbnails", side_effect=ValueError(SECRET)):
                await self.check_warning("миниатюры")
        self.assertIn(code, logs.output[0])
        self.assertIn("RuntimeError", logs.output[0])
        self.assertIn("ValueError", logs.output[1])
        self.assertRegex(logs.output[0], r"test_reading_diagnostics\.py:\d+")
        self.assertNotIn("https://", str(logs.output))
        self.assertNotIn(SECRET, str(logs.output))

    async def test_missing_file_stops_week_once(self):
        self.config.update(enabled=True, tg="-100123456789")
        with patch.object(self.plan, "resolve", new_callable=AsyncMock):
            await self.plan.handle("reading-save", 1, dict(config=self.config, revision=0), self.now)
        self.missing = {FOLDER + "/Облака.png"}
        await self.plan.tick(self.now)
        await self.plan.tick(self.now)
        self.plan.bot.assert_not_awaited()
        self.plan.bot.send_message.assert_not_awaited()
        self.assertIn("Облака.png", self.plan.read()["status"])
        for minutes in (1, 4, 5):
            await self.plan.tick(self.now + timedelta(minutes=minutes))
        self.plan.bot.send_message.assert_awaited_once()

    @staticmethod
    def redirect(status, location):
        response = Response(status, b"")
        response.headers = {"Location": location}
        return response

    async def test_redirects_and_no_credentials(self):
        target = "https://mds.storage.yandex.net/object?secret=%2F" + SECRET
        for status in (301, 302, 303, 307, 308):
            self.session.get.reset_mock()
            self.session.get.side_effect = [
                self.redirect(status, target), Response(200, self.data),
                self.redirect(302, "/a"), self.redirect(307, target), Response(200, self.data),
                Response(200, self.data),
            ]
            self.assertEqual(len((await self.preview())["images"]), 3)
            calls = self.session.get.call_args_list
            self.assertEqual(str(calls[1].args[0]), target)
            self.assertTrue(all(call.kwargs == {"allow_redirects": False} for call in calls))

    async def test_bad_redirects_never_followed(self):
        for location in ("https://mds.storage.yandex.net.example.com/a", "//evil.invalid/a",
                         "http://mds.storage.yandex.net/a", "https://mds.storage.yandex.net:8080/a",
                         "https://user:pw@mds.storage.yandex.net/a", "https://@mds.storage.yandex.net/a",
                         "https://[bad", "file:///etc", " "):
            self.session.get.reset_mock()
            self.session.get.side_effect = [self.redirect(302, location)]
            await self.check_warning("Недопустимый адрес")
            self.session.get.assert_called_once()
        self.session.get.side_effect = [self.redirect(302, "/a"), self.redirect(302, URL)]
        await self.check_warning("Циклическое")
        self.session.get.side_effect = [self.redirect(308, f"/{n}") for n in range(4)]
        await self.check_warning("Слишком много")

    async def test_retry_and_truncation(self):
        self.session.get.side_effect = [TimeoutError(SECRET), Response(503, b"")] + [Response(200, self.data)]*3
        self.assertEqual(len((await self.preview())["images"]), 3)
        self.assertEqual([x.args[0] for x in self.pause.await_args_list], [1, 2])
        self.session.get.side_effect = [Response(200, self.data[:-2]), Response(200, self.data), Response(200, self.data)]
        result = await self.preview()
        self.assertEqual(list(result["checks"].values()), ["Ошибка", "✓", "✓"])

    async def test_missing_file_recovers(self):
        self.config.update(enabled=True, tg="-100123456789")
        self.plan.bot.return_value = [1, 2, 3]
        with patch.object(self.plan, "resolve", new_callable=AsyncMock):
            await self.plan.handle("reading-save", 1, dict(config=self.config, revision=0), self.now)
            self.missing = {FOLDER + "/Облака.png"}
            await self.plan.tick(self.now)
            entry = self.plan.read()["history"][0]
            self.assertEqual((entry["stage"], entry["attempt"], entry["http"]), ("Наличие файла", 1, 404))
            self.assertNotIn(SECRET, json.dumps(entry))
            self.missing.clear()
            await self.plan.tick(self.now + timedelta(seconds=59))
            self.plan.bot.assert_not_awaited()
            await self.plan.tick(self.now + timedelta(minutes=1))
            self.plan.bot.assert_awaited_once()
            self.plan.bot.send_message.assert_not_awaited()

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bot.posters.web import install


class PosterWeb(unittest.IsolatedAsyncioTestCase):
    async def test_chunk_upload_is_private_and_atomic(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, REMINDER_POSTER_ROOT=folder), patch(
            "bot.report_server.telegram_actor", return_value=123
        ) as actor, patch("bot.posters.web.load_templates") as load, patch("bot.posters.web.render_png"):
            root = Path(folder)
            (root/"templates").mkdir()
            path = root/"templates/nbc-layers.json"
            path.write_bytes(b"old")
            load.side_effect = lambda file: self.assertEqual(file.read_bytes(), b"firstlast")
            registry = MagicMock()
            app = web.Application(client_max_size=128*1024)
            install(app, registry, MagicMock(), "test")
            async with TestClient(TestServer(app)) as client:
                url = "/reports/posters?action=upload&revision=0&size=9&offset="
                part = await client.post(url+"0", data=b"first")
                self.assertEqual(part.status, 200)
                key = (await part.json())["key"]
                self.assertEqual(path.read_bytes(), b"old")
                headers = {"X-Poster-Upload": key}
                actor.return_value = 456
                self.assertEqual((await client.post(url+"5", data=b"last", headers=headers)).status, 400)
                actor.return_value = 123
                self.assertEqual((await client.post(url+"4", data=b"last", headers=headers)).status, 400)
                self.assertEqual(path.read_bytes(), b"old")
                self.assertEqual((await client.post(url+"5", data=b"last", headers=headers)).status, 200)
                self.assertEqual(path.read_bytes(), b"firstlast")
                self.assertEqual((await client.post(url+"0", data=b"first")).status, 400)
                registry.require_active_service_editor.side_effect = PermissionError
                self.assertEqual((await client.post("/reports/posters")).status, 403)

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

    async def test_manual_confirmation_carries_anchor_and_expired_week_rolls(self):
        from datetime import datetime, timedelta
        from bot.posters.runtime import MOSCOW, DEFAULT, occurrence

        def build(root, registry, c, now, anchor):
            return occurrence(c,now,anchor), {}, {}, anchor.isoformat(), "Период"

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, REMINDER_POSTER_ROOT=folder), patch(
            "bot.report_server.telegram_actor", return_value=123
        ), patch("bot.posters.web.datetime") as clock, patch("bot.posters.web.build", side_effect=build):
            clock.fromisoformat = datetime.fromisoformat
            now = datetime(2027,1,8,18,tzinfo=MOSCOW)
            clock.now.return_value = now
            app = web.Application()
            install(app, MagicMock(), MagicMock(), "test")
            async with TestClient(TestServer(app)) as client:
                data = {"config":dict(DEFAULT, freq=2, paused=False), "revision":0}
                preview = await (await client.post("/reports/posters?action=preview", json=data)).json()
                clock.now.return_value = now + timedelta(minutes=3)
                data.update(anchor=preview["anchor"],fingerprint=preview["fingerprint"])
                self.assertEqual((await client.post("/reports/posters?action=save",json=data)).status,200)
                clock.now.return_value = now + timedelta(days=10)
                next_preview = await (await client.post("/reports/posters")).json()
                self.assertEqual(next_preview["start"],"2027-01-24")
                self.assertFalse(next_preview["approved"])

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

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
                saved = await (await client.post("/reports/posters")).json()
                self.assertEqual(saved["config"]["freq"], 2)
                self.assertFalse(saved["config"]["paused"])
                self.assertEqual(saved["anchor"], preview["anchor"])
                self.assertTrue(saved["approved"])
                clock.now.return_value = now + timedelta(days=10)
                next_preview = await (await client.post("/reports/posters")).json()
                self.assertEqual(next_preview["start"],"2027-01-24")
                self.assertFalse(next_preview["approved"])

    async def test_next_approval_keeps_current_disk_refresh(self):
        from datetime import datetime
        from bot.posters.runtime import MOSCOW, DEFAULT, Publisher, occurrence

        now = datetime(2027, 1, 9, 18, tzinfo=MOSCOW)
        anchor = datetime(2027, 1, 4, 18, tzinfo=MOSCOW)
        config = dict(DEFAULT, day=0, lead=48, paused=False)
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, REMINDER_POSTER_ROOT=folder), patch(
            "bot.report_server.telegram_actor", return_value=123
        ), patch("bot.posters.web.datetime") as clock, patch("bot.posters.web.build", return_value=(
            occurrence(config,now,anchor), {}, {}, "next", "Период"
        )), patch.object(Publisher, "run", return_value=None):
            clock.fromisoformat = datetime.fromisoformat
            clock.now.return_value = now
            store = Publisher(Path(folder), MagicMock(), MagicMock())
            store.store(dict(config=config, actor=123, anchor=anchor.isoformat(), revision=0, log=[],
                             published="2027-01-10", approved="previous"), "Опубликовано")
            app = web.Application()
            install(app, MagicMock(), MagicMock(), "test")
            async with TestClient(TestServer(app)) as client:
                response = await client.post("/reports/posters?action=save",json={
                    "revision":1, "config":config, "fingerprint":"next"
                })
                self.assertEqual(response.status,200)
                self.assertEqual(store.read()["approvals"], {"2027-01-10":"previous", "2027-01-17":"next"})
                self.assertEqual(store.read()["published"],"2027-01-10")
                # A failed first upload must still retry under the original approval.
                state = store.read()
                state.update(published=None, failed="previous", preview="next")
                store.store(state, "Сбой первой загрузки")
                (Path(folder)/"yandex").write_text("mock")
                disk = AsyncMock()
                disk.destination.return_value = "/Служение/file.png"
                delivery = occurrence(config,now,anchor,delivery=True)
                def prepare(*args, **kwargs):
                    if kwargs.get("delivery"):
                        return delivery, {"16x9":"/file.png"}, {"slide":b"slide"}, "previous", "Текущий"
                    return occurrence(config,now,anchor), {}, {}, "next", "Следующий"
                with patch.dict(os.environ, CREDENTIALS_DIRECTORY=folder), patch(
                    "bot.posters.runtime.Disk", return_value=disk
                ), patch("bot.posters.runtime.build", side_effect=prepare):
                    await store.tick(now)
                disk.publish.assert_awaited_once_with("/Служение/file.png", b"slide", True)
                self.assertEqual(store.read()["approvals"]["2027-01-17"], "next")

"""Simulate an interrupted client without replacing dispatch, controls or delivery."""
import asyncio
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bot.posters.options import paths_for, upgrade
from bot.posters.runtime import DEFAULT, MOSCOW, occurrence
from bot.posters.web import install


class DispatchIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_photo(self):
        await self.exercise(0)

    async def test_document(self):
        await self.exercise(1)

    async def exercise(self, mode):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "yandex").write_text("fixture")
        self.enterContext(patch.dict(os.environ, REMINDER_POSTER_ROOT=str(root), CREDENTIALS_DIRECTORY=str(root)))
        self.enterContext(patch("bot.report_server.telegram_actor", return_value=7))
        registry, bot, disk = Mock(), AsyncMock(), AsyncMock()
        registry.list_services.return_value = []
        registry.service_admin_display_names.return_value = {7: "Admin"}
        app = web.Application()
        pub = install(app, registry, bot, "test")
        now = datetime(2026, 12, 31, 16, tzinfo=MOSCOW)
        config = upgrade(dict(DEFAULT, tg=True, cid="-1001", disk=True, formats=1, sendAs=mode, paused=True))
        config.update(weeks=1, routes=[dict(cid="-1001", topic=0), dict(cid="-1002", topic=2),
                                      dict(cid="-1002", topic=3)], folders=["/TEST/А/Копия", "/TEST/Б/Копия"])
        pub.store(dict(config=config, actor=7, revision=0, log=[], anchor=now.isoformat()), "init", 7)
        self.enterContext(patch("bot.posters.controls.datetime", wraps=datetime)).now.return_value = now
        release = occurrence(config, now, now)
        paths = paths_for(release, config, ("16x9", "1x1"))
        prepared = release, paths, {"tg": b"tg", "slide": b"slide"}, "version", "10 января"
        self.enterContext(patch("bot.posters.controls.build", return_value=prepared))
        self.enterContext(patch("bot.posters.controls.thumbnail", return_value="image"))
        for mod in ("controls", "delivery"):
            self.enterContext(patch("bot.posters." + mod + ".check_route", return_value="Чат"))
        self.enterContext(patch("bot.posters.delivery.Disk", return_value=disk))
        disk.api.return_value = {"type": "dir"}
        gate, entered = asyncio.Event(), asyncio.Event()

        async def hold(*args):
            entered.set()
            await gate.wait()
            return "uploaded and verified"

        disk.publish.side_effect = hold
        url = "/reports/posters?action="
        data = dict(operation="a"*32, command="now", confirm=True, skip=False, config=config,
                    revision=pub.read()["revision"], fingerprint="version")
        async with TestClient(TestServer(app)) as client:
            async def post(action, body=data):
                response = await client.post(url + action, json=body)
                return await response.json()

            try:
                (await client.post(url + "dispatch", json=data)).close()  # discard acknowledgement
                await asyncio.wait_for(entered.wait(), 2)
                for action in ("progress", "dispatch"):
                    self.assertEqual(await post(action), {"outcome": "running"})
                self.assertIn("error", await post("dispatch", dict(data, operation="b"*32)))
                pending = await asyncio.wait_for(post("settings", {}), 0.5)
                self.assertEqual(pending["field"], "dispatch")
            finally:
                gate.set()
            for _ in range(100):
                if (await post("progress"))["outcome"] == "done":
                    break
                await asyncio.sleep(.01)
            self.assertEqual(await post("dispatch"), {"outcome": "done"})
            self.assertIn("завершена", (await post("settings", {}))["log"][0])
        reopened = web.Application()
        install(reopened, registry, bot, "test")
        async with TestClient(TestServer(reopened)) as client:
            self.assertEqual(await post("dispatch"), {"outcome": "done"})
        sent, other = (bot.send_document, bot.send_photo) if mode else (bot.send_photo, bot.send_document)
        other.assert_not_awaited()
        self.assertCountEqual([(call.kwargs["chat_id"], call.kwargs.get("message_thread_id"))
                               for call in sent.await_args_list], [(-1001, None), (-1002, 2), (-1002, 3)])
        self.assertCountEqual([call.args for call in disk.publish.await_args_list], [
            (path, b"slide" if fmt == "16x9" else b"tg", True)
            for (_, fmt), path in paths.items()
        ])
        events = [entry.get("event") for entry in pub.read()["history"]]
        self.assertEqual(events.count("Отправлено в Telegram"), 3)
        self.assertEqual(events.count("Загружено на Диск"), 4)

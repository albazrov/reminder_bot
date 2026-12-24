import asyncio
import os
import socket
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession, ClientConnectorError
from aiohttp.test_utils import unused_port

from bot import config, editor_bridge, readiness, report_server
from bot.service_registry import ServiceRegistry
from tests.test_reminder_journal import signed


class EmbeddedWebTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "registry.sqlite"
        self.registry = ServiceRegistry(self.path)
        self.registry.initialize(1001, -99999)
        self.registry.set_service_enabled(1001, "sound", True)
        self.bot = AsyncMock()
        self.bot.me.return_value = SimpleNamespace(username="test_bot")
        self.port = unused_port()
        self.url = f"http://127.0.0.1:{self.port}/reports/"
        self.credentials = SimpleNamespace(report_url="https://example.org/reports/",
                                           report_port=str(self.port), admin_tg_id=1001, bot_token="fixture")

    def serve(self):
        return report_server.bot_web(self.registry, self.bot, self.credentials, timezone.utc)

    async def test_one_listener_for_assets_journal_and_direct_editor(self):
        async with ClientSession() as client:
            with patch.object(editor_bridge, "forward", side_effect=AssertionError):
                async with self.serve() as url:
                    self.assertEqual(url, self.credentials.report_url)
                    self.assertFalse(Path(editor_bridge.socket_path(self.path)).exists())
                    for resource in ("", "editor", "report.js", "editor.css"):
                        async with client.get(self.url + resource) as response:
                            self.assertEqual(response.status, 200)
                            self.assertEqual(response.headers["Cache-Control"], "no-store")
                    for uid, expected in ((1001, 200), (2002, 403)):
                        async with client.post(self.url + "api", headers={"X-Telegram-Init-Data": signed(uid)}) as r:
                            self.assertEqual(r.status, expected)
                    self.registry.add_service_admin(1001, "sound", 2002)
                    data = dict(service="sound", month=datetime.now(timezone.utc).strftime("%Y-%m"),
                                payload={"action": "load"}, init_data=signed(2002))
                    async def post(**fields):
                        async with client.post(self.url + "editor-api", json={**data, **fields}) as r:
                            return r.status
                    self.assertEqual(await post(), 200)
                    self.assertEqual(await post(init_data=signed(age=901)), 403)
                    self.assertEqual(await post(service="kitchen"), 403)
                    async with readiness.service_lock("sound"):
                        self.assertEqual(await post(payload={"action": "save"}), 409)
                    self.registry.remove_service_admin(1001, "sound", 2002)
                    self.assertEqual(await post(), 403)
            with self.assertRaises(ClientConnectorError):
                await client.get(self.url)
        self.bot.send_message.assert_not_called()

    async def test_busy_editor_leaves_capacity_for_journal_and_authentication(self):
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def busy(raw, args):
            nonlocal calls
            calls += 1
            if calls == 2:
                started.set()
            await release.wait()
            return report_server.web.json_response({})

        data = dict(service="sound", month=datetime.now(timezone.utc).strftime("%Y-%m"),
                    payload={"action": "load"}, init_data=signed())
        with patch.object(editor_bridge, "editor_handler", return_value=busy):
            async with self.serve(), ClientSession() as client:
                async def post(payload):
                    async with client.post(self.url + "editor-api", json=payload) as r:
                        return r.status

                pending = [asyncio.create_task(post(data)) for _ in range(3)]
                try:
                    await asyncio.wait_for(started.wait(), 3)
                    self.assertEqual(await asyncio.wait_for(post(dict(data, init_data="")), 2), 403)
                    async with client.post(self.url + "api", headers={"X-Telegram-Init-Data": signed()},
                                           timeout=3) as response:
                        self.assertEqual(response.status, 200)
                    self.assertEqual(calls, 2)
                finally:
                    release.set()
                    results = await asyncio.gather(*pending)
                self.assertEqual(results, [200, 200, 200])

    async def test_port_conflict_or_invalid_config_does_not_block_polling(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", self.port))
            sock.listen()
            for port in (str(self.port), "80", "65536", "abc"):
                self.credentials.report_port = port
                with self.assertLogs("reminder_bot.debug.web", "ERROR"):
                    async with self.serve() as url:
                        self.assertIsNone(url)
                        self.assertFalse(Path(editor_bridge.socket_path(self.path)).exists())

    async def test_legacy_and_disabled_modes(self):
        self.credentials.report_url = None
        async with self.serve():
            self.bot.me.assert_not_called()
        self.credentials.report_url = "https://example.org/reports/"
        self.credentials.report_port = None
        async with self.serve() as url:
            self.assertEqual(url, self.credentials.report_url)
            self.assertTrue(Path(editor_bridge.socket_path(self.path)).is_socket())

    def test_port_is_opt_in(self):
        with patch.object(config, "PROJECT_DIR", self.path.parent), patch.dict(os.environ, {
            "BOT_TOKEN": "fixture", "ADMIN_TG_ID": "1001", "GROUP_CHAT_ID": "-1",
            "YANDEX_PUBLIC_URL": "https://example.org",
        }, clear=True):
            self.assertIsNone(config.load_credentials().report_port)
            os.environ["REMINDER_REPORT_PORT"] = "8096"
            self.assertEqual(config.load_credentials().report_port, "8096")

import os
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch
from urllib.parse import urljoin

from aiohttp.test_utils import TestClient, TestServer

from bot import editor_bridge, mini_app, readiness, schedule_plan
from bot.excel_parser import RosterMember
from bot.report_server import create_app
from bot.service_registry import ServiceRegistry
from bot.team_api import install_team_routes
from tests.test_reminder_journal import signed


class EditorHttpTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "registry.sqlite"
        self.registry = ServiceRegistry(self.path)
        self.registry.initialize(1001, -99999)
        self.client = TestClient(TestServer(create_app(self.path, "fixture", 1001, timezone.utc)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.month = datetime.now(timezone.utc).strftime("%Y-%m")
        self.request = dict(init_data=signed(), service="sound", month=self.month, payload={"action": "load"})
        self.bot = AsyncMock()
        self.bot.me.return_value = SimpleNamespace(username="test_bot")

    async def post(self, **args):
        return await self.client.post("/reports/editor-api", json={**self.request, **args})

    async def test_report_and_editor_navigation_follows_installed_routes(self):
        self.registry.set_service_enabled(1001, "sound", True)
        handler = await editor_bridge.editor_handler(self.registry, self.bot, timezone.utc)
        app = create_app(self.path, "fixture", 1001, timezone.utc, editor_handler=handler)
        mini_app.install(app, self.registry, self.bot, "fixture", 1001, timezone.utc)
        install_team_routes(app, self.registry, "fixture", timezone.utc, bot=self.bot)
        embedded = TestClient(TestServer(app))
        await embedded.start_server()
        self.addAsyncCleanup(embedded.close)
        async with editor_bridge.editor_bridge(self.registry, self.bot, "fixture", timezone.utc, True):
            for client, full in ((self.client, False), (embedded, True)):
                for page in ("/reports/", f"/reports/editor?service=sound&month={self.month}&team=1"):
                    response = await client.get(page)
                    self.assertEqual(response.status, 200)
                    html = await response.text()
                    self.assertEqual("<script data-mini-app" in html, full)
                    assets = {urljoin(page, item) for item in re.findall(r'(?:src|href)="([^"]+)"', html)
                              if not item.startswith("https://")}
                    for extension in ("js", "css"):
                        self.assertEqual("/reports/nav." + extension in assets, full)
                    for asset in assets:
                        self.assertEqual((await client.get(asset)).status, 200, asset)
                self.assertEqual((await client.get("/reports/app")).status, 200 if full else 404)
                directory = await client.post("/reports/directory", headers={"X-Telegram-Init-Data": signed()})
                self.assertEqual(directory.status, 200 if full else 404)
                loaded = await client.post("/reports/editor-api", json=self.request)
                self.assertEqual(loaded.status, 200, await loaded.text())
                self.assertEqual((await loaded.json())["status"], "empty")

    async def test_no_access_to_editor_data_without_valid_signature(self):
        self.assertEqual((await self.post(init_data=signed(age=1800))).status, 503)
        for raw in ("", None, signed(age=3601), signed() + "&user=x", signed(-1)):
            self.assertEqual((await self.post(init_data=raw)).status, 403)
        for args in ({"month": "2000-01"}, {"service": "../sound"}, {"payload": []}):
            self.assertEqual((await self.post(**args)).status, 400)
        self.assertEqual((await self.post()).status, 503)
        self.assertEqual((await self.client.get("/reports/editor-api")).status, 405)
        for name in ("editor", "editor.js", "editor.css"):
            response = await self.client.get("/reports/" + name)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertNotIn("unsafe-inline", response.headers["Content-Security-Policy"])

    async def test_service_admin_cannot_read_report_or_other_service(self):
        self.registry.set_service_enabled(1001, "sound", True)
        self.registry.add_service_admin(1001, "sound", 2002)
        async with editor_bridge.editor_bridge(self.registry, self.bot, "fixture", timezone.utc, True):
            self.assertEqual(os.stat(editor_bridge.socket_path(self.path)).st_mode & 0o777, 0o600)
            auth = signed(2002)
            result = await self.post(init_data=auth)
            self.assertEqual(result.status, 200, await result.text())
            self.assertEqual((await result.json())["service"]["id"], "sound")
            self.assertEqual((await self.post(init_data=auth, service="kitchen")).status, 403)
            journal = await self.client.post("/reports/api", headers={"X-Telegram-Init-Data": auth})
            self.assertEqual(journal.status, 403)
            self.registry.remove_service_admin(1001, "sound", 2002)
            self.assertEqual((await self.post(init_data=auth)).status, 403)

    async def test_access_revoked_while_reading_excel_style(self):
        self.registry.set_service_enabled(1001, "sound", True)
        self.registry.add_service_admin(1001, "sound", 2002)
        def revoke(*args):
            self.registry.remove_service_admin(1001, "sound", 2002)

        with patch("bot.schedule_editor.execute", return_value={"tasks": [{"name": "звук"}]}), \
                patch("bot.schedule_style.editor_accents", side_effect=revoke):
            async with editor_bridge.editor_bridge(self.registry, self.bot, "fixture", timezone.utc, True):
                self.assertEqual((await self.post(init_data=signed(2002))).status, 403)

    async def test_signed_save_and_approval_reject_replay_without_queuing_messages(self):
        self.registry.set_group_chat(1001, "sound", -1005555, enabled=True)
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Анна", ("звук",)), RosterMember("Людмила", ("звук",)),
            RosterMember("Иван", ("сборка",)),
        ]})
        code = self.registry.issue_max_link_code(1001, "sound")
        self.registry.redeem_max_link_code(code, -9001, "Команда")
        dates = schedule_plan.free_run("sound", *map(int, self.month.split("-")))["dates"]
        self.registry.save_schedule_draft(
            "sound", self.month, run_id=None, dates=dates, tasks=schedule_plan.plan_tasks(self.registry, "sound"),
            slots={day: {"звук": ["Анна"], "сборка": ["Иван"]} for day in dates}, last_served={},
        )
        with self.registry._connection() as db:
            prior = db.execute("SELECT COUNT(*) FROM max_messages").fetchone()[0]
        async with editor_bridge.editor_bridge(self.registry, self.bot, "fixture", timezone.utc, True):
            initial = await (await self.post()).json()
            edit = dict(action="save", version=initial["version"], operations=[
                dict(op="replace", day=dates[0], task="звук", person="Анна", new_person="Людмила"),
            ])
            response = await self.post(payload=edit)
            self.assertEqual(response.status, 200, await response.text())
            draft = await response.json()
            self.assertEqual(draft["slots"][dates[0]]["звук"], ["Людмила"])
            self.assertEqual((await self.post(payload=edit)).status, 409)
            approve = dict(action="approve", version=draft["version"], acknowledged_warnings=draft["warnings"])
            async with readiness.service_lock("sound"):
                self.assertEqual((await self.post(payload=approve)).status, 409)
                self.assertIsNone(self.registry.get_schedule_plan("sound", self.month)["approved"])
            response = await self.post(payload=approve)
            self.assertEqual(response.status, 200, await response.text())
            self.assertTrue((await response.json())["has_approved"])
            self.assertEqual((await self.post(payload=approve)).status, 409)
        saved = self.registry.get_schedule_plan("sound", self.month)
        self.assertEqual(saved["approved"][dates[0]]["звук"], ["Людмила"])
        self.assertFalse(saved["message_ids"])
        with self.registry._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM max_messages").fetchone()[0], prior)
        self.bot.send_message.assert_not_called()

    async def test_approval_stops_only_its_poll_and_retries_without_recalculating(self):
        import logging
        registry = self.registry
        registry.set_group_chat(1001, "sound", -1005555, enabled=True)
        registry.bind_service_member(1001, "sound", "Анна", 501, tasks=["звук"])
        dates = schedule_plan.free_run("sound", *map(int, self.month.split("-")))["dates"]
        run = registry.create_readiness_run("sound", self.month, status="open", dates=dates,
                                            poll_id="open", chat_id=-1005555, message_id=707)
        registry.save_schedule_draft(
            "sound", self.month, run_id=run["id"], dates=dates, tasks=schedule_plan.plan_tasks(registry, "sound"),
            slots={day: {"звук": ["Анна"], "сборка": []} for day in dates}, last_served={},
        )
        self.bot.stop_poll.side_effect = TimeoutError
        async with editor_bridge.editor_bridge(registry, self.bot, "fixture", timezone.utc, True):
            before = await (await self.post()).json()
            payload = dict(action="approve", version=before["version"], stop_poll=True,
                           acknowledged_warnings=before["warnings"])
            with patch("bot.schedule_plan.ensure_plan") as build:
                response = await self.post(payload=payload)
                self.assertEqual(response.status, 200, await response.text())
                approved = await response.json()
                self.assertTrue(approved["poll_stop_failed"])
                self.assertFalse(approved["poll_open"])
                self.assertEqual((await self.post(payload=payload)).status, 409)
                self.bot.stop_poll.assert_awaited_once_with(-1005555, 707)
                self.bot.send_message.assert_not_awaited()
                self.bot.stop_poll.side_effect = None
                retry, = registry.list_unfinished_readiness_runs()
                self.assertEqual(retry["id"], run["id"])
                await readiness.finish_run(self.bot, registry, retry, registry.get_service("sound"),
                                           timezone.utc, 1001, logging.getLogger(__name__), 4096)
                build.assert_not_called()
            self.assertEqual(registry.list_unfinished_readiness_runs(), [])
            self.assertEqual(approved["version"], (await (await self.post()).json())["version"])
            self.assertEqual(self.bot.stop_poll.await_count, 2)
            self.bot.send_message.assert_awaited_once()

    async def test_approval_link_is_only_a_preview(self):
        self.registry.set_service_enabled(1001, "sound", True)
        with patch("bot.schedule_editor.execute", return_value={"has_approved": True}) as execute:
            async with editor_bridge.editor_bridge(self.registry, self.bot, "fixture", timezone.utc, True):
                result = await self.post(payload={"action": "approve", "version": "v1"})
                data = await result.json()
                self.assertEqual(data["links"], {
                    key: f"https://t.me/test_bot?start={key}_{self.month.replace('-', '')}_sound"
                    for key in ("repl", "texts", "view", "send")
                })
                self.assertEqual(data["publish_url"],
                                 "https://t.me/test_bot?start=send_" + self.month.replace("-", "") + "_sound")
                execute.assert_called_once_with(ANY, 1001, "sound", self.month,
                                                {"action": "approve", "version": "v1"})
                self.bot.send_message.assert_not_called()


class CommonMessageTest(unittest.TestCase):
    def test_allowed_fields_and_no_format_expressions(self):
        for text in ("{month.__class__}", "{foo}", "{month:999999999}", "{", "a" * 801, "\x00LINK"):
            with self.assertRaises(ValueError):
                schedule_plan.validate_common_template(text)
        settings = {"plan_common_template": "Для {service_name} на {month}"}
        service = {"id": "sound", "name": "Звук"}
        title = schedule_plan.publication_title(service, "2027-01", False, settings)
        self.assertTrue(title.endswith("\n\nДля Звук на январь 2027"))
        parts = schedule_plan.max_publication_payload(
            SimpleNamespace(service_display_names=lambda service_id: {}), service, "2027-01", {}, None,
            settings=settings, text="Задания",
        )
        self.assertTrue(parts[0].endswith("\n\nДля Звук на январь 2027\n\nЗадания"))

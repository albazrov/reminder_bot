import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from bot import editor_bridge, readiness, schedule_plan
from bot.excel_parser import RosterMember
from bot.report_server import create_app
from bot.service_registry import ServiceRegistry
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

    async def test_no_access_to_editor_data_without_valid_signature(self):
        for raw in ("", None, signed(age=901), signed() + "&user=x", signed(-1)):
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

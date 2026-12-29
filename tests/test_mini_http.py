from datetime import datetime, timezone
import unittest
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from bot import identity_sync, mini_app
from bot.report_server import create_app
from tests.test_reminder_journal import signed
from tests.test_team_directory import TeamFixture


class MiniHttpTest(TeamFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db.execute("UPDATE services SET enabled=1 WHERE id IN ('kitchen','sound')")
        identity_sync.prepare(self.db)
        self.db.commit()
        self.month = datetime.now(timezone.utc).strftime("%Y-%m")
        app = create_app(self.registry.path, "fixture", 1001, timezone.utc)
        self.bot = AsyncMock()
        mini_app.install(app, self.registry, self.bot, "fixture", 1001, timezone.utc)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def api(self, action, status=200, *, sid="kitchen", actor=2001, **params):
        response = await self.client.post("/reports/app-api", json={
            "init_data": signed(actor), "service": sid, "month": self.month,
            "payload": dict(action=action, **params),
        })
        result = await response.json()
        self.assertEqual(response.status, status, result.get("error"))
        return result

    async def test_directory_scope_and_replay(self):
        self.assertEqual((await self.client.get("/reports/app")).status, 200)
        self.assertEqual((await self.client.post("/reports/directory")).status, 403)
        directory = await self.client.post("/reports/directory", headers={"X-Telegram-Init-Data": signed(2001)})
        self.assertEqual([s["id"] for s in (await directory.json())["services"]], ["kitchen"])
        await self.api("info", 403, sid="sound")
        prepared = await self.api("prepare", kind="calculate")
        token = prepared["nonce"]
        await self.api("commit", 400, actor=1001, nonce=token)
        await self.api("commit", nonce=token)
        await self.api("commit", 400, nonce=token)
        self.assertTrue((await self.api("info"))["draft"])
        archive = await self.api("prepare", kind="archive")
        await self.api("commit", nonce=archive["nonce"])
        data = await self.api("info")
        self.assertFalse(data["draft"])
        self.assertEqual(len(data["archive"]), 1)
        self.bot.send_message.assert_not_called()

    async def test_reject_stale_calculation_and_revoked_editor(self):
        token = (await self.api("prepare", kind="calculate"))["nonce"]
        self.registry.set_service_member_day(1001, "kitchen", "Анна", -2)
        await self.api("commit", 400, nonce=token)
        self.assertIsNone(self.registry.get_schedule_plan("kitchen", self.month))
        token = (await self.api("prepare", kind="calculate"))["nonce"]
        self.db.execute("DELETE FROM service_admins WHERE telegram_id=2001")
        self.db.commit()
        await self.api("commit", 403, nonce=token)
        self.assertIsNone(self.registry.get_schedule_plan("kitchen", self.month))

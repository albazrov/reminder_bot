from datetime import date, datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from bot import identity_sync, mini_app
from bot.schedule_plan import month_end, previous_month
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

    async def test_group_refresh_sees_committed_rules_and_skips_failed_edits(self):
        observed = []

        async def refresh():
            reminders = self.registry.get_service("kitchen")["group_reminders"]
            observed.append([(r["reminder_time"], r["enabled"]) for r in reminders
                             if r["reminder_time"] in {"15:06", "15:07"}])

        jobs = AsyncMock(side_effect=refresh)
        self.registry.web_context = SimpleNamespace(refresh_service_reminder_jobs=jobs)
        info = await self.api("info")
        task = next(t for t in info["tasks"] if t["name"] == "A")
        rule = dict(id=None, key=task["key"], days=2, time="15:06", enabled=True,
                    body="{task} · {task_responsibles}", ttl=7)
        await self.api("group", version=info["version"], **rule)
        self.assertEqual(observed, [[("15:06", True)]])
        await self.api("group", 400, version=info["version"], **rule)
        info = await self.api("info")
        rule.update(id=next(r["id"] for r in info["reminders"] if r["task"] == "A"), time="15:07")
        await self.api("group", 400, version=info["version"], **{**rule, "ttl": 48})
        jobs.assert_awaited_once_with()
        await self.api("group", version=info["version"], **rule)
        self.assertEqual(observed[-1], [("15:07", True)])
        await self.api("task", version=(await self.api("info"))["version"], key=task["key"],
                       enabled=False, difficulty=task["difficulty"], show_schedule_label=task["show_schedule_label"],
                       day_offset=task["day_offset"], min=task["people_needed"], max=task["people_max"])
        self.assertEqual(jobs.await_count, 3)
        self.assertEqual(observed[-1], [("15:07", False)])

    async def test_calculation_preview_loads_excel_without_refreshing_reference_data(self):
        loader = AsyncMock(return_value=[])
        self.registry.web_context = SimpleNamespace(load_upcoming_service_events=loader)
        year, month = previous_month(*map(int, self.month.split("-")))

        await self.api("prepare", kind="calculate")

        loader.assert_awaited_once_with(
            since=date(year, month, 1), until=month_end(year, month),
            excel_only=True, refresh_reference_data=False,
        )
        self.assertIsNone(self.registry.get_schedule_plan("kitchen", self.month))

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

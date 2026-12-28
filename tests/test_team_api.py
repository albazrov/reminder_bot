import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from datetime import datetime, timezone

from aiohttp.test_utils import TestClient, TestServer

from bot.excel_parser import RosterMember
from bot.report_server import create_app
from bot.team_api import install_team_routes
from tests.test_reminder_journal import signed
from tests.test_team_directory import TeamFixture


class TeamHttpTest(TeamFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db.commit()
        self.app = create_app(self.registry.path, "fixture", 1001, timezone.utc)
        self.bot = SimpleNamespace(
            me=AsyncMock(return_value=SimpleNamespace(username="fixture_bot")),
            get_chat=AsyncMock(return_value=SimpleNamespace(id=3001, type="private", username="Updated")),
        )
        install_team_routes(self.app, self.registry, "fixture", timezone.utc, bot=self.bot)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def post(self, action, actor=2001, service="kitchen", age=0, **params):
        return await self.client.post("/reports/team-api", json={
            "init_data": signed(actor, age=age), "service": service,
            "month": datetime.now(timezone.utc).strftime("%Y-%m"),
            "payload": {"action": action, **params},
        })

    async def test_binding_link_only_for_all_service_editor(self):
        limited = await (await self.post("load", membership_id=self.key)).json()
        self.assertNotIn("link", limited["telegram"])
        self.bot.get_chat.assert_not_awaited()
        card = await (await self.post("load", actor=1001, membership_id=self.key)).json()
        self.bot.get_chat.assert_awaited_once_with(3001)
        self.assertEqual(card["telegram"]["username"], "updated")
        self.assertTrue(card["telegram"]["link"].startswith("https://t.me/fixture_bot?start=bind_"))
        self.assertNotIn("revision", card["telegram"])

    async def test_bot_profile_timeout_still_returns_card_without_binding_link(self):
        class LegacyTimeout(Exception):
            pass

        self.bot.me.side_effect = LegacyTimeout
        with patch.object(asyncio, "TimeoutError", LegacyTimeout):
            response = await self.post("load", actor=1001, membership_id=self.key)
        self.assertEqual(response.status, 200)
        self.bot.me.assert_awaited_once()
        info = (await response.json())["telegram"]
        self.assertNotIn("link", info)
        self.assertNotIn("revision", info)

    async def test_list_load_save_and_replay(self):
        response = await self.post("list")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        member, = (await response.json())["members"]
        self.assertEqual(member, {"membership_id": self.key, "local_name": "Анна"})
        card = await (await self.post("load", membership_id=self.key)).json()
        section, = card["memberships"]
        other, = card["other_services"]
        self.assertEqual(set(other), {"name", "dates", "days"})
        changes = [{"membership_id": self.key, "revision": section["revision"], "fields": {"day_offset": -3}}]
        for status in (200, 409):
            result = await self.post("save", membership_id=self.key, changes=changes)
            self.assertEqual(result.status, status)
        self.assertEqual(self.registry.list_service_members("kitchen")[0]["day_offset"], -3)

    async def test_rejects_stale_init_data_and_out_of_scope_requests(self):
        self.assertEqual((await self.post("list", age=901)).status, 403)
        self.assertEqual((await self.post("list", actor=9999)).status, 403)
        self.assertEqual((await self.post("list", service="sound")).status, 403)
        self.assertEqual((await self.post("load", membership_id=True)).status, 403)
        self.assertEqual((await self.post("list", role="super")).status, 400)
        self.assertEqual((await self.client.get("/reports/team-api")).status, 405)

    async def test_regular_app_has_no_team_route(self):
        normal = create_app(self.registry.path, "fixture", 1001, timezone.utc)
        self.assertNotIn("/reports/team-api", {r.canonical for r in normal.router.resources()})

    async def test_assets_and_read_only_other_service(self):
        for name in ("team", "team.js", "team.css"):
            response = await self.client.get("/reports/" + name)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertNotIn("unsafe-inline", response.headers["Content-Security-Policy"])
        self.assertEqual((await self.client.get("/reports/team.py")).status, 404)
        foreign = self.db.execute(
            "SELECT membership_id FROM memberships WHERE service_id='sound' LIMIT 1"
        ).fetchone()[0]
        self.assertEqual((await self.post("load", membership_id=foreign)).status, 403)

    async def test_directory_groups_only_authorized_memberships(self):
        result = await (await self.post("directory")).json()
        self.assertEqual(list(result["services"]), ["kitchen"])
        self.assertEqual(len(result["members"]), 1)
        self.assertEqual([row["id"] for row in result["members"][0]["entries"]], ["kitchen"])
        result = await (await self.post("directory", actor=1001)).json()
        self.assertEqual(len(result["members"]), 2)
        self.assertEqual(sorted(len(p["entries"]) for p in result["members"]), [1, 2])

    async def test_manual_tasks_survive_excel_removal_but_explicit_exclusion_wins(self):
        roster = {"kitchen": [RosterMember(name, ("A",)) for name in ("Ира", "Оля", "Лена", "Вера")]}
        registry = self.registry
        registry.sync_service_rosters(roster)
        registry.bind_service_member(2001, "kitchen", "Ира", 501)
        registry.set_service_member_tasks(2001, "kitchen", "Ира", ["D"])
        registry.set_service_member_tasks(2001, "kitchen", "Лена", [])
        registry.sync_service_rosters({"kitchen": []})
        # A manual assignment can also be made after the Excel row disappears.
        registry.set_service_member_tasks(2001, "kitchen", "Вера", ["D"])
        registry.initialize(1001, -10001)
        listing = await (await self.post("list")).json()
        self.assertNotIn("Вера", {p["local_name"] for p in listing["members"]})
        registry.bind_service_member(2001, "kitchen", "Вера", 502)
        registry.set_service_member_tasks(2001, "kitchen", "Оля", ["D"])
        registry.set_responsible_contact(2001, "kitchen", "D", "Оля", 503)
        self.assertEqual(
            {p["name"] for p in registry.readiness_people("kitchen") if p["in_roster"]},
            {"Анна", "Ира", "Вера", "Оля"},
        )
        directory = await (await self.post("directory")).json()
        members = {p["local_name"]: p["entries"][0]["membership_id"] for p in directory["members"]}
        self.assertEqual(set(members), {"Анна", "Ира", "Вера", "Оля"})
        key = members["Ира"]
        card = await (await self.post("load", membership_id=key)).json()
        self.assertEqual([task["name"] for task in card["memberships"][0]["tasks"]], ["D"])
        registry.sync_service_rosters(roster)
        registry.sync_service_rosters({"kitchen": []})
        self.assertEqual((await self.post("load", membership_id=key)).status, 200)
        registry.remove_service_member(2001, "kitchen", "Ира")
        registry.sync_service_rosters(roster)
        registry.initialize(1001, -10001)
        self.assertNotIn("Ира", {p["name"] for p in registry.readiness_people("kitchen")})
        listing = await (await self.post("list")).json()
        self.assertNotIn("Ира", {p["local_name"] for p in listing["members"]})
        self.assertEqual((await self.post("load", membership_id=key)).status, 403)

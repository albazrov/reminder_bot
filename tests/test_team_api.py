import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from datetime import date, datetime, timezone

from aiohttp.test_utils import TestClient, TestServer

from bot.excel_parser import RosterMember
from bot.report_server import create_app
from bot.team_api import _execute, install_team_routes
from tests.test_reminder_journal import signed
from tests.test_team_directory import TeamFixture


class TeamCalendarTest(TeamFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        from bot import identity_sync

        self.db.execute("UPDATE services SET enabled=1 WHERE id IN ('sound','kitchen')")
        identity_sync.prepare(self.db)
        self.db.commit()

    def plan(self, sunday, *, approved=True, name="Аня", days=None, history=None):
        slots = {sunday: {"A": [name]}}
        self.registry.save_schedule_draft(
            "sound", sunday[:7], run_id=None, dates=[sunday], tasks=[{"name": "A", "needed": 1}],
            slots=slots, last_served=history or {}, days=days,
        )
        if approved:
            self.registry.approve_schedule_plan(1001, "sound", sunday[:7], slots, chat_id=None, message_id=None,
                                                days=days)

    def entries(self):
        directory = _execute(self.registry, 1001, "sound", "2027-01", {"action": "directory"})
        return {entry["local_name"]: entry for person in directory["members"]
                for entry in person["entries"] if entry["id"] == "sound"}

    def test_editor_never_assigns_neighboring_months_to_a_namesake(self):
        from bot.schedule_editor import execute

        for offset in (0, 5):
            with self.subTest(offset=offset):
                self.plan("2026-12-27", days={"2026-12-27": {"Аня": offset}})
                self.plan("2027-01-10", name="Анна", approved=False)
                def load():
                    return execute(self.registry, 1001, "sound", "2027-01", {"action": "load"})

                field = "current_dates" if offset else "previous_dates"
                self.assertIn("Аня", load()[field])
                self.registry.remove_service_member(1001, "sound", "Аня")
                self.registry.bind_service_member(1001, "sound", "Аня", 4001 + offset, tasks=["A"])
                self.assertNotIn("Аня", load()[field] or {})

    def test_returning_label_does_not_inherit_dates_or_previous_assignment(self):
        from bot import schedule_plan

        self.plan("2026-12-27")
        self.plan("2027-01-03")
        before = self.entries()["Аня"]
        self.assertEqual(before["dates"], ["2027-01-03"])
        self.assertEqual(before["previous"], "2026-12-27")
        self.registry.remove_service_member(1001, "sound", "Аня")
        self.registry.bind_service_member(1001, "sound", "Аня", 4001, tasks=["A"])
        after = self.entries()["Аня"]
        self.assertNotEqual(before["membership_id"], after["membership_id"])
        self.assertEqual(after["dates"], [])
        self.assertIsNone(after["previous"])
        people = self.registry.readiness_people("sound")
        _, dates, previous = schedule_plan.member_month_assignments(self.registry, "sound", date(2027, 1, 1), people)
        self.assertNotIn("Аня", dates)
        self.assertNotIn("Аня", previous)
        card = _execute(self.registry, 1001, "sound", "2027-01",
                        {"action": "load", "membership_id": after["membership_id"]})
        # A re-created contact can also be awaiting identity review.
        self.assertFalse(card["memberships"][0]["dates"])

    def test_approved_replacement_chain_and_reapproval_use_the_actual_owner(self):
        self.plan("2027-01-03")
        self.registry.bind_service_member(1001, "sound", "Мария", 4001, tasks=["A"])
        self.registry.set_replacement("sound", "2027-01-03", "A", "Аня", "Анна", 3002, "", "admin", 1001)
        self.registry.set_replacement("sound", "2027-01-03", "A", "Анна", "Мария", 4001, "", "admin", 1001)
        entries = self.entries()
        self.assertEqual(entries["Аня"]["dates"], [])
        self.assertEqual(entries["Анна"]["dates"], [])
        self.assertEqual(entries["Мария"]["dates"], ["2027-01-03"])
        self.plan("2027-01-03")
        entries = self.entries()
        self.assertEqual(entries["Аня"]["dates"], ["2027-01-03"])
        self.assertEqual(entries["Мария"]["dates"], [])

    def test_shifted_approved_date_and_draft_without_a_label_based_history(self):
        self.plan("2026-12-27", days={"2026-12-27": {"Аня": 5}})
        self.plan("2027-01-10", approved=False)
        self.assertEqual(self.entries()["Аня"]["dates"], ["2027-01-01", "2027-01-10"])

    def test_calendar_does_not_infer_previous_owner_from_last_served_label(self):
        self.plan("2027-01-10", approved=False, history={"Аня": "2026-12-31"})
        self.assertIsNone(self.entries()["Аня"]["previous"])

    def test_cross_service_card_uses_only_approved_membership_assignments(self):
        self.plan("2027-01-03")
        self.registry.set_schedule_slots(1001, "sound", "2027-01", {"2027-01-03": {"A": ["Анна"]}})
        card = _execute(self.registry, 2001, "kitchen", "2027-01", {"action": "load", "membership_id": self.key})
        self.assertEqual(card["other_services"][0]["dates"], ["2027-01-03"])
        self.registry.set_replacement("sound", "2027-01-03", "A", "Аня", "Анна", 3002, "", "admin", 1001)
        card = _execute(self.registry, 2001, "kitchen", "2027-01", {"action": "load", "membership_id": self.key})
        self.assertEqual(card["other_services"][0]["dates"], [])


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
        self.assertEqual((await self.post("list", age=3601)).status, 403)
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

    async def test_directory_keeps_telegram_and_pair_visibility_scoped(self):
        with self.registry._connection() as db:
            db.execute("UPDATE services SET enabled=1 WHERE id IN ('kitchen','sound')")
        self.registry.set_member_together(1001, "kitchen", "Анна", "sound", "Анна")
        self.registry.set_user_notifications_enabled(3001, "kitchen", True)
        self.registry.set_service_member_limit(2001, "kitchen", "Анна", (1, 3))
        self.registry.set_service_member_day(2001, "kitchen", "Анна", -2)
        await self.post("load", actor=1001, membership_id=self.key)
        limited = await (await self.post("directory")).json()
        member, = limited["members"]
        entry, = member["entries"]
        self.assertEqual(member["username"], "")
        self.assertEqual(entry["partner"], "Связь с другим служением")
        self.assertEqual(entry["tasks"], ["A", "D"])
        self.assertTrue(entry["individual"])
        self.assertEqual((entry["month_min"], entry["month_max"], entry["day_offset"]), (1, 3, -2))
        self.assertIs(entry["notifications"], True)
        self.assertNotIn("3001", json.dumps(limited))
        self.assertNotIn("sound", json.dumps(limited))
        full = await (await self.post("directory", actor=1001)).json()
        linked = next(person for person in full["members"] if len(person["entries"]) == 2)
        self.assertEqual(linked["username"], "updated")
        sections = {entry["id"]: entry for entry in linked["entries"]}
        self.assertEqual(sections["kitchen"]["partner"], "Анна — " + full["services"]["sound"])
        self.assertIs(sections["sound"]["notifications"], False)
        self.assertNotIn("3001", json.dumps(full))
        self.bot.get_chat.assert_awaited_once()

    async def test_directory_keeps_guest_replacements_separate_from_local_namesakes(self):
        for month, plan in (
            ("2026-12", {"2026-12-27": {"A": ["Аня"]}}),
            ("2027-01", {"2027-01-03": {"A": ["Анна"]}, "2027-01-10": {"A": ["Аня"]}}),
        ):
            self.db.execute(
                "INSERT INTO schedule_plans(service_id,month,dates_json,tasks_json,slots_json,"
                "approved_json,updated_at) VALUES ('sound',?,?,'[]',?,?,CURRENT_TIMESTAMP)",
                (month, json.dumps(list(plan)), json.dumps(plan), json.dumps(plan)),
            )
        self.db.execute(
            "INSERT INTO service_replacements(service_id,event_date,task,old_name,new_name,telegram_id,source,created_at) "
            "VALUES ('sound','2027-01-03','A','Анна','Аня',9001,'admin',CURRENT_TIMESTAMP)"
        )
        self.db.commit()
        result = _execute(self.registry, 1001, "sound", "2027-01", {"action": "directory"})
        entries = {row["local_name"]: row for p in result["members"] for row in p["entries"] if row["id"] == "sound"}
        self.assertEqual(entries["Аня"]["schedule"], "approved")
        self.assertEqual(entries["Аня"]["dates"], ["2027-01-10"])
        self.assertEqual(entries["Аня"]["previous"], "2026-12-27")
        self.assertEqual(entries["Анна"]["dates"], [])
        self.assertNotIn("9001", json.dumps(result))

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

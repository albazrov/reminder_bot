"""Both web entry points share the authenticated, insert-only team operation."""
import asyncio
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from bot import identity_sync, team_telegram
from bot.identity_catalog import backfill_catalog
from bot.readiness import service_lock
from bot.team_api import _execute
from bot.team_binding import binding_account, confirm_binding, preview_binding
from bot.team_changes import StaleCard
from bot.team_create import NameConflict
from tests import test_team_api
from tests.test_team_directory import TeamFixture


class CreateFixture(TeamFixture):
    def setUp(self):
        super().setUp()
        self.db.execute("UPDATE services SET enabled=1 WHERE id IN ('sound','kitchen')")
        self.db.execute(
            "INSERT INTO service_members(service_id,name,telegram_id,username,source,tasks_json,updated_at) "
            "VALUES ('sound','Фёдор',4001,'example','manual','[\"A\"]',CURRENT_TIMESTAMP)"
        )
        backfill_catalog(self.db)
        identity_sync.prepare(self.db)
        self.db.commit()
        self.issue_ids = dict(self.db.execute(
            "SELECT name,issue_id FROM service_tasks WHERE service_id='kitchen'"
        ))


class TeamCreateTest(CreateFixture, unittest.TestCase):
    def request(self, actor=2001, service="kitchen", action="create", **fields):
        return _execute(self.registry, actor, service, "2027-01", dict(action=action, **fields))

    def test_create_revalidates_task_ids_within_service(self):
        options = self.request(action="create_options")
        ids = dict(zip(options["tasks"], options["issue_ids"]))
        for wrong in ([ids["D"]], [True], [], None):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                self.request(name="Тест", bind=False, tasks=["A"], issue_ids=wrong)
        result = self.request(name="Тест", bind=False, tasks=["A"], issue_ids=[ids["A"]])
        self.assertTrue(result["saved"])

    def test_create_requires_ids_and_rejects_recreated_task_with_the_same_name(self):
        def task_id():
            options = self.request(action="create_options")
            return options["issue_ids"][options["tasks"].index("Repeat")]

        self.registry.add_service_task(2001, "kitchen", "Repeat")
        stale = task_id()
        with self.registry._connection() as db:
            db.execute("DELETE FROM service_tasks WHERE service_id='kitchen' AND issue_id=?", (stale,))
        self.registry.add_service_task(2001, "kitchen", "Repeat")
        current = task_id()
        self.assertNotEqual(stale, current)
        data = dict(name="Новичок", bind=False, tasks=["Repeat"])
        before = list(self.db.iterdump())
        for fields in ({}, {"issue_ids": [stale]}):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, "Список задач изменился"):
                self.request(**data, **fields)
        self.assertEqual(list(self.db.iterdump()), before)
        created = self.request(**data, issue_ids=[current])
        self.assertEqual([row[0] for row in self.db.execute(
            "SELECT issue_id FROM membership_issues WHERE service_id='kitchen' AND membership_id=?",
            (created["membership_id"],),
        )], [current])

    def test_create_once_without_telegram_and_bind_later(self):
        events = []
        self.registry.on_change = lambda: events.append(True)
        options = self.request(action="create_options")
        self.assertIn("A", options["tasks"])
        self.assertNotIn("B", options["tasks"])
        self.assertEqual(options["existing"], [])
        self.assertEqual(options["names"], [])
        data = dict(name="  Ирина   Тестова ", short_name="Ира", tasks=["A", "D"],
                    issue_ids=[self.issue_ids["A"], self.issue_ids["D"]], month_max=2, bind=False)
        result = self.request(**data)
        mid = result["membership_id"]
        self.assertEqual(result["local_name"], "Ирина Тестова")
        self.assertEqual(result["telegram"], {})
        self.assertIsNone(binding_account(self.db, mid))
        self.assertEqual(events, [True])
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM configuration_audit WHERE action='team_member_created' AND actor_id=2001"
        ).fetchone()[0], 1)
        card = self.request(action="load", membership_id=mid)
        member, = card["memberships"]
        self.assertEqual((member["short_name"], member["month_min"], member["month_max"]), ("Ира", 0, 2))
        self.assertEqual([task["name"] for task in member["tasks"]], ["A", "D"])
        self.assertTrue(any(row["name"] == "Ирина Тестова" and row["in_roster"]
                            for row in self.registry.readiness_people("kitchen")))
        for duplicate in [data, dict(data, name="ирина тестова", short_name="Другое"),
                          dict(data, name="Ира", short_name="")]:
            with self.assertRaises(NameConflict):
                self.request(**duplicate)
        self.assertEqual(events, [True])
        args = self.registry, 2001, mid, card["telegram"]["revision"], 6001, "example_user"
        confirm_binding(*args, preview_binding(*args)["token"])
        self.assertEqual(binding_account(self.db, mid), 6001)
        self.assertEqual(self.registry.list_user_tasks(6001, "kitchen"), ["A", "D"])
        with self.db:
            self.db.execute("BEGIN")
            for stage in identity_sync.STAGES:
                self.assertEqual(stage.discrepancies(self.db), [])

    def test_insert_only_names_and_tasks_are_checked_before_writes(self):
        before = list(self.db.iterdump())
        data = dict(name="Тест", tasks=["A"], issue_ids=[self.issue_ids["A"]], bind=False)
        for changes in ({"telegram_id": 3001}, {"username": "example"}, {"bind": 1}, {"name": "@someone"},
                        {"name": "  "}, {"name": "Тест · 9"}, {"name": "А\nБ"}, {"name": "я" * 33},
                        {"short_name": "я" * 33}, {"short_name": "Анна"}, {"name": " аннА "},
                        {"tasks": []}, {"tasks": ["B"]}, {"tasks": ["Звук"]}, {"tasks": ["A", "A"]},
                        {"tasks": [True]}, {"month_max": False}, {"month_max": 6}, {"separate": 1}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.request(**{**data, **changes})
        with self.assertRaises(PermissionError):
            self.request(service="sound", **data)
        with self.assertRaises(PermissionError):
            self.request(actor=9999, **data)
        with patch.object(self.registry, "set_service_member_limit", side_effect=ValueError):
            with self.assertRaises(ValueError):
                self.request(**data, month_max=1)
        self.assertEqual(before, list(self.db.iterdump()))

    def test_historical_owners_or_pending_login_are_never_claimed(self):
        slots = json.dumps({"2027-01-03": {"D": ["Лена · 5001"]}})
        approved = json.dumps({"2027-01-03": {"D": ["Ирина"]}})
        self.db.execute(
            "INSERT INTO schedule_plans(service_id,month,dates_json,tasks_json,slots_json,approved_json,updated_at) "
            "VALUES ('kitchen','2027-01','[]','[]',?,?,CURRENT_TIMESTAMP)", (slots, approved),
        )
        self.db.execute("INSERT INTO service_member_exclusions(service_id,name,created_at) "
                        "VALUES ('kitchen','Мария',CURRENT_TIMESTAMP)")
        self.db.execute(
            "INSERT INTO username_bindings(service_id,name,username,actor_id,created_at) "
            "VALUES ('kitchen','Алиса','example',1001,CURRENT_TIMESTAMP)"
        )
        identity_sync.sync(self.db)
        self.db.commit()
        before = list(self.db.iterdump())
        for name in ("лена", "Ирина", "Мария", "Алиса"):
            with self.subTest(name=name), self.assertRaises(NameConflict):
                self.request(name=name, tasks=["A"], issue_ids=[self.issue_ids["A"]], bind=True, separate=True)
        self.assertEqual(before, list(self.db.iterdump()))

    def test_namesake_requires_explicit_choice_without_inheriting_other_account(self):
        with self.assertRaises(NameConflict):
            self.request(actor=1001, name="Федор", tasks=["A"], issue_ids=[self.issue_ids["A"]], bind=False)
        new = self.request(actor=1001, name="Федор", tasks=["A"], issue_ids=[self.issue_ids["A"]], bind=False, separate=True)
        self.assertIsNone(binding_account(self.db, new["membership_id"]))

    def test_verified_addition_rechecks_both_permissions_and_source_revision(self):
        options = self.request(actor=1001, action="create_options")
        self.assertEqual(options["fold"]["ß"], "ss")
        existing, = options["existing"]
        self.assertEqual(set(existing), {"membership_id", "local_name", "service_name", "tasks", "revision"})
        self.assertEqual(existing["local_name"], "Фёдор")
        data = dict(source_membership_id=existing["membership_id"], revision=existing["revision"],
                    tasks=["D"], issue_ids=[self.issue_ids["D"]])
        with self.assertRaises(PermissionError):
            self.request(**data)
        with self.assertRaises(ValueError):
            self.request(actor=1001, **data, name="Ирина")
        self.registry.set_service_member_tasks(1001, "sound", "Фёдор", ["C"])
        with self.assertRaises(StaleCard):
            self.request(actor=1001, **data)
        current, = self.request(actor=1001, action="create_options")["existing"]
        data["revision"] = current["revision"]
        result = self.request(actor=1001, **data)
        self.assertEqual(binding_account(self.db, result["membership_id"]), 4001)
        self.assertEqual(self.registry.list_user_tasks(4001, "sound"), ["C"])
        self.assertEqual(self.registry.list_user_tasks(4001, "kitchen"), ["D"])
        self.assertEqual(self.request(actor=1001, action="create_options")["existing"], [])

    def test_implicit_task_and_disabled_service(self):
        self.db.execute("DELETE FROM service_tasks WHERE service_id='books'")
        self.db.execute("UPDATE services SET enabled=1 WHERE id='books'")
        identity_sync.sync(self.db)
        self.db.commit()
        options = self.request(actor=1001, service="books", action="create_options")
        self.assertTrue(options["implicit"])
        task, = options["tasks"]
        result = self.request(actor=1001, service="books", name="Ира", tasks=[task],
                              issue_ids=options["issue_ids"], bind=False)
        card = self.request(actor=1001, service="books", action="load", membership_id=result["membership_id"])
        self.assertEqual([t["name"] for t in card["memberships"][0]["tasks"]], [task])
        self.db.execute("UPDATE services SET enabled=0 WHERE id='books'")
        identity_sync.sync(self.db)
        self.db.commit()
        with self.assertRaises(PermissionError):
            self.request(actor=1001, service="books", name="Оля", tasks=[task],
                         issue_ids=options["issue_ids"], bind=False)


class TeamCreateHttpTest(CreateFixture, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_team_api.TeamHttpTest.asyncSetUp
    post = test_team_api.TeamHttpTest.post

    async def test_private_link_only_to_creator_then_recheck_access(self):
        payload = dict(name="Ирина", bind=True, tasks=["A"], issue_ids=[self.issue_ids["A"]])
        missing = await self.post("create", name="Ирина", bind=True, tasks=["A"])
        self.assertEqual(missing.status, 400)
        async with service_lock("kitchen"):
            self.assertEqual((await self.post("create", **payload)).status, 409)
        self.assertEqual((await self.post("create", age=3601, **payload)).status, 403)
        self.assertEqual((await self.post("create", telegram_id=3001, **payload)).status, 400)
        response = await self.post("create", **payload)
        self.assertEqual(response.status, 200)
        result = await response.json()
        self.assertNotIn("revision", result["telegram"])
        self.assertFalse(result["telegram"]["bound"])
        token = result["telegram"]["link"].split("?start=bind_")[1]
        self.assertIsNone(team_telegram.take_link(self.registry, 1001, token))
        mid, revision, _ = team_telegram.take_link(self.registry, 2001, token)
        self.assertEqual(mid, result["membership_id"])
        self.assertIsNone(team_telegram.take_link(self.registry, 2001, token))
        self.assertEqual(team_telegram.check_link(self.registry, 2001, mid, revision), "Ирина")
        self.assertEqual((await self.post("create", **payload)).status, 409)
        self.db.execute("DELETE FROM service_admins WHERE telegram_id=2001")
        self.db.commit()
        with self.assertRaises(PermissionError):
            team_telegram.check_link(self.registry, 2001, mid, revision)

    async def test_telegram_failure_preserves_created_card_and_deferred_creation_skips_bot(self):
        later = await self.post("create", name="Лена", tasks=["A"], issue_ids=[self.issue_ids["A"]], bind=False)
        self.assertEqual((await later.json())["telegram"], {})
        self.bot.me.assert_not_awaited()
        self.bot.me.side_effect = asyncio.TimeoutError
        response = await self.post("create", name="Тест", tasks=["A"], issue_ids=[self.issue_ids["A"]], bind=True)
        result = await response.json()
        self.assertTrue(result["saved"])
        self.assertNotIn("link", result["telegram"])
        self.assertNotIn("revision", result["telegram"])
        self.assertIsNone(binding_account(self.db, result["membership_id"]))


@unittest.skipUnless(shutil.which("node"), "Для проверки JavaScript нужен Node.js")
class TeamCreateUiTest(unittest.TestCase):
    def test_create_form(self):
        subprocess.run(["node", "--test", str(Path(__file__).with_name("team_create_ui.test.js"))],
                       capture_output=True, text=True, check=True)

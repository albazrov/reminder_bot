"""Authenticated Mini App configuration on the migrated registry, without HTTP or Telegram."""
import asyncio
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from bot import identity_sync, mini_app
from bot.excel_parser import RosterMember, ServiceAssignment, ServiceEvent
from tests.test_team_directory import TeamFixture


MONTH = "2027-01"


class MiniConfigurationTest(TeamFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("UPDATE services SET enabled=1 WHERE id IN ('kitchen','sound')")
        identity_sync.prepare(self.db)
        self.db.commit()
        self.registry.on_change = Mock()

    def call(self, action="info", *, actor=2001, service="kitchen", **params):
        return mini_app.configuration(self.registry, actor, service, MONTH, {"action": action, **params})

    def task(self, name="A", **params):
        return next(t for t in self.call(**params)["tasks"] if t["name"] == name)

    def save(self, action, **params):
        return self.call(action, version=self.call()["version"], **params)

    def test_launch_requires_chat_and_no_existing_or_skipped_run(self):
        with self.registry._connection() as db:
            db.execute("UPDATE services SET group_chat_id=NULL WHERE id='kitchen'")
        self.assertFalse(self.call()["can_launch"])
        with self.registry._connection() as db:
            db.execute("UPDATE services SET group_chat_id=-100 WHERE id='kitchen'")
        self.assertTrue(self.call()["can_launch"])
        self.registry.create_readiness_run("kitchen", MONTH, status="skipped")
        self.assertFalse(self.call()["can_launch"])
        self.assertIsNone(self.call()["poll"])

    def test_report_template_invalidates_old_forms(self):
        old = self.call()
        self.save("report", body="Отчёт за неделю")
        self.assertEqual(self.call()["report"], "Отчёт за неделю")
        with self.assertRaises(ValueError):
            self.call("report", version=old["version"], body=None)
        self.save("report", body=None)
        self.assertIsNone(self.call()["report"])

    def test_poll_counts_only_people_who_have_tasks(self):
        with self.registry._connection() as db:
            snapshot = mini_app._EditorSnapshot(self.registry, db, 2001, "kitchen", MONTH)
            eligible = next(p["key"] for p in snapshot.people if p["tasks"])
            snapshot.people = [*snapshot.people, {"key": "other", "tasks": []}]
            snapshot.summary = SimpleNamespace(answered={eligible: [], "other": []})
            self.assertEqual(snapshot.poll_counts(), (1, 1))

    def test_scoped_directory_config_and_read_only_calculation(self):
        listing = mini_app.directory(self.registry, 2001, 1001, timezone.utc)
        self.assertEqual([s["id"] for s in listing["services"]], ["kitchen"])
        self.assertFalse(listing["journal"])
        self.assertEqual(self.call()["task_builtin"], self.registry.resolve_group_text({"task": "A"}, {}))
        self.assertIsNone(listing["system"])
        self.assertEqual(self.call()["admins"], [])
        self.assertTrue(self.call(actor=1001)["admins"])
        self.assertEqual(mini_app.directory(self.registry, 1001, 1001, timezone.utc)["system"]["timezone"], "UTC")
        self.assertTrue(mini_app.directory(self.registry, 1001, 1001, timezone.utc)["journal"])
        with self.assertRaises(PermissionError):
            mini_app.directory(self.registry, 3001, 1001, timezone.utc)
        with self.assertRaises(PermissionError):
            self.call(service="sound")
        self.assertEqual(self.call()["count"], 1)
        self.assertEqual(self.task()["count"], 1)
        self.assertEqual(self.task("B")["count"], 0)
        visible = json.dumps({k: v for k, v in self.call().items() if k != "version"}, ensure_ascii=False)
        self.assertNotIn("telegram_id", visible)
        self.assertNotIn("actor_id", visible)
        self.assertNotIn("group_chat_id", visible)
        self.assertNotIn("3001", visible)
        preview, params = asyncio.run(mini_app.prepare(
            self.registry, 2001, "kitchen", MONTH, "calculate", timezone.utc,
        ))
        self.assertTrue(preview)
        self.assertNotIn("3001", preview)
        self.assertTrue(params["dates"])
        self.assertIsNone(self.registry.get_schedule_plan("kitchen", MONTH))
        self.registry.on_change.assert_not_called()

    def test_excel_preview_uses_actual_dates_and_has_no_write_side_effects(self):
        async def loader(**options):
            self.assertTrue(options["excel_candidate"])
            self.assertFalse(options["with_replacements"])
            self.assertEqual(options["required_month"], date(2027, 1, 1))
            options["source_out"]["digest"] = "workbook-version"
            return [ServiceEvent("kitchen", date(2027, 1, 3), (ServiceAssignment("A", "Анна"),))]

        self.registry.web_context = SimpleNamespace(load_upcoming_service_events=loader)
        preview, (params, digest) = asyncio.run(mini_app.prepare(
            self.registry, 2001, "kitchen", MONTH, "excel", timezone.utc,
        ))
        self.assertIn("Анна", preview)
        self.assertEqual(params["slots"]["2027-01-03"]["A"], ["Анна"])
        self.assertEqual(digest, "workbook-version")
        self.assertIsNone(self.registry.get_schedule_plan("kitchen", MONTH))
        self.registry.on_change.assert_not_called()

    def test_revocation_and_disabling_prevent_stale_writes(self):
        version = self.call()["version"]
        with self.registry._connection() as db:
            db.execute("DELETE FROM service_admins WHERE telegram_id=2001")
        with self.assertRaises(PermissionError):
            self.call("default", version=version, body="Нельзя записать")
        with self.registry._connection() as db:
            db.execute("UPDATE services SET enabled=0 WHERE id='kitchen'")
        with self.assertRaises(PermissionError):
            self.call(actor=1001)
        with self.assertRaises(PermissionError):
            self.call("default", actor=1001, version=version, body="Нельзя записать")

    def test_unbound_namesake_rejoining_cannot_reuse_previous_version(self):
        rows = [RosterMember("Тестовый участник", ("A",))]
        self.registry.sync_service_rosters({"sound": rows})
        old = self.call(actor=1001, service="sound")
        self.registry.sync_service_rosters({"sound": []})
        self.registry.sync_service_rosters({"sound": rows})
        current = self.call(actor=1001, service="sound")
        self.assertEqual(old["count"], current["count"])
        self.assertNotEqual(old["version"], current["version"])
        with self.assertRaises(ValueError):
            self.call("default", actor=1001, service="sound", body="Старая версия", version=old["version"])

    def test_poll_answers_are_part_of_the_reviewed_version(self):
        day = "2027-01-03"
        self.registry.create_readiness_run("kitchen", MONTH, status="open", dates=[day],
                                           deadline="2026-12-29T20:00:00+03:00", poll_id="poll")
        before = self.call()
        self.assertTrue(before["poll"]["open"])
        self.assertEqual(before["poll"]["answered"], 0)
        self.registry.record_readiness_answer("poll", 3001, "", "Анна", [day])
        after = self.call()
        self.assertEqual(after["poll"]["answered"], 1)
        self.assertNotEqual(before["version"], after["version"])

    def test_only_one_concurrent_writer_can_use_a_version(self):
        version = self.call()["version"]

        def update(body):
            try:
                self.call("default", version=version, body=body)
            except ValueError as exc:
                self.assertIn("изменил", str(exc).lower())
                return None
            return body

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(update, ["Первый текст", "Второй текст"]))
        self.assertEqual(outcomes.count(None), 1)
        self.assertEqual(self.call()["default"], next(text for text in outcomes if text))
        self.registry.on_change.assert_called_once()

    def test_bulk_schedule_reuses_the_individual_rule_and_rolls_back_missing_contact(self):
        original = self.registry.ensure_user_text(3001, "kitchen", "A")
        self.registry.set_user_service_schedule(3001, "kitchen", ["A"], 2, "18:05")
        self.assertEqual(self.registry.ensure_user_text(3001, "kitchen", "A"), original)
        with self.assertRaises(ValueError):
            self.registry.set_user_service_schedule(3001, "kitchen", ["A", "Unknown"], 3, "19:12")
        rule, = self.task()["rules"]
        self.assertEqual((rule["days"], rule["time"]), (2, "18:05"))

    def test_templates_reset_independently_and_rules_do_not_expose_private_messages(self):
        key = self.task()["key"]
        self.registry.set_user_service_schedule(3001, "kitchen", ["A"], 2, "18:05")
        self.registry.set_user_notifications_enabled(3001, "kitchen", True)
        self.save("default", body="Служение {service_name} · {sunday_date}")
        self.save("personal", key=key, body="Здравствуйте, {name}! Задача {task}")
        self.save("personal", key=self.task("D")["key"], body="Ещё одна задача")
        self.assertEqual(self.task()["template"], "Здравствуйте, {name}! Задача {task}")
        rule, = self.task()["rules"]
        self.assertEqual(rule, {"name": "Анна", "days": 2, "time": "18:05", "enabled": True, "notifications": True})
        self.save("personal", key=key, body=None)
        self.assertIsNone(self.task()["template"])
        self.assertEqual(self.task("D")["template"], "Ещё одна задача")
        self.assertIn("{service_name}", self.call()["default"])
        self.save("default", body=None)
        self.assertIsNone(self.call()["default"])
        with self.assertRaises(ValueError):
            self.save("default", body="{task_responsibles}")
        with self.assertRaises(ValueError):
            self.save("personal", key=key, body="{unknown}")
        self.assertIsNone(self.task()["template"])

    def test_group_scope_and_invalid_ttl_roll_back_entire_edit(self):
        data = dict(id=None, key=self.task()["key"], days=2, time="15:06", enabled=True,
                    body="{task} · {task_responsibles}", ttl=7)
        with self.assertRaises(ValueError):
            self.save("group", **{**data, "enabled": 0})
        self.save("group", **{**data, "time": "15:05", "enabled": False})
        added = next(row for row in self.call()["reminders"] if row["reminder_time"] == "15:05")
        self.assertFalse(added["enabled"])
        self.save("group", **data)
        rule = next(row for row in self.call()["reminders"] if row["reminder_time"] == "15:06")
        self.assertEqual((rule["task"], rule["ttl_hours"]), ("A", 7))
        data.update(id=rule["id"], enabled=False, time="15:07", ttl=48)
        before = self.call()
        with self.assertRaises(ValueError):
            self.save("group", **data)
        self.assertEqual(self.call(), before)
        data["ttl"] = 3
        with self.assertRaises(ValueError):
            self.save("group", **{**data, "key": self.task("D")["key"]})
        self.save("group", **data)
        saved = next(row for row in self.call()["reminders"] if row["id"] == rule["id"])
        self.assertEqual((saved["enabled"], saved["reminder_time"], saved["ttl_hours"]), (False, "15:07", 3))
        data["id"] = self.registry.add_group_reminder(1001, "sound", 2, "15:06")
        with self.assertRaises(PermissionError):
            self.save("group", **data)

    def test_task_edits_use_scoped_ids_and_preserve_transaction_boundaries(self):
        key = self.task()["key"]
        foreign = self.task(actor=1001, service="sound")["key"]
        self.assertNotEqual(key, foreign)
        for invalid in ("A", foreign):
            with self.assertRaises((ValueError, KeyError, PermissionError)):
                self.save("personal", key=invalid, body="Не записывать")
        data = dict(key=key, enabled=True, show_schedule_label=False, difficulty=3, day_offset=-1, min=2, max=3)
        self.save("task", **data)
        task = self.task()
        self.assertEqual((task["difficulty"], task["day_offset"], task["people_needed"], task["people_max"]),
                         (3, -1, 2, 3))
        self.assertFalse(task["show_schedule_label"])
        data.update(enabled=False, difficulty=2, min=4, max=2)
        with self.assertRaises(ValueError):
            self.save("task", **data)
        self.assertEqual(self.task(), task)

    def test_dependencies_resolve_task_ids_and_reject_cross_service_keys(self):
        anchor, duty = self.task()["key"], self.task("D")["key"]
        foreign = self.task(actor=1001, service="sound")["key"]
        with self.assertRaises((ValueError, KeyError, PermissionError)):
            self.save("dependency", key=duty, anchors=[foreign], mode="required")
        self.save("dependency", key=duty, anchors=[anchor], mode="preferred")
        self.assertEqual(self.task("D")["requires_any"], ["A"])
        self.assertEqual(self.task("D")["dependency_mode"], "preferred")
        self.save("dependency", key=duty, anchors=[], mode=None)
        self.assertEqual(self.task("D")["requires_any"], [])

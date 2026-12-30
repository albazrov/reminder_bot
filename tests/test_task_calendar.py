"""Monthly task rules on an upgraded, identity-backed database."""
import asyncio
import logging
import sqlite3
import unittest
from datetime import date

from bot import identity_sync, mini_app, readiness, schedule_editor, schedule_plan, schedule_planner, task_calendar
from tests.test_team_directory import TeamFixture

MONTH = "2027-01"
DAYS = task_calendar.sundays(MONTH)


class CalendarTest(TeamFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("UPDATE services SET enabled=1 WHERE id='kitchen'")
        identity_sync.prepare(self.db)
        self.db.commit()
        self.task = next(t for t in self.info()["tasks"] if t["name"] == "A")

    def info(self, month=MONTH):
        return mini_app.configuration(self.registry, 2001, "kitchen", month, {"action": "info"})

    def save(self, dates, **kwargs):
        return mini_app.configuration(self.registry, 2001, "kitchen", MONTH, {
            "action": "calendar", "key": self.task["key"], "version": self.info()["version"],
            "selected": dates, "frequency": "selected", **kwargs,
        })

    def test_bundle_and_optional_duties_respect_omissions(self):
        day = date.fromisoformat(DAYS[0])
        for options in ({"bundles": {"p": frozenset("AB")}},
                        {"dependencies": {"B": ("A",)}, "dependency_modes": {"B": "preferred"}}):
            plan = schedule_planner.build_plan(schedule_planner.PlanInput(
                dates=(day,), needed={"A": 1, "B": 1}, free={"p": frozenset({day})},
                tasks={"p": frozenset("AB")}, skipped=frozenset({(day, "B")}), **options))
            self.assertEqual(plan.slots[day, "B"], [])
            self.assertEqual(plan.required(), 1)
            self.assertFalse(plan.gaps())
        with self.assertRaises(task_calendar.CalendarError):
            task_calendar.validate([{"name":"A", "skip_dates": DAYS}, {"name":"B", "requires_any":["A"]}], DAYS)

    def test_calendar_rehearsal(self):
        self.save(DAYS[:1])
        copy = sqlite3.connect(":memory:")
        self.addCleanup(copy.close)
        self.db.backup(copy)
        self.db.execute("BEGIN IMMEDIATE")
        identity_sync.prepare(self.db)
        self.db.commit()
        for db in self.db, copy:
            self.assertEqual(list(db.execute("PRAGMA foreign_key_check")), [])
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM task_calendar_revisions").fetchone()[0], 1)
            plan = db.execute("EXPLAIN QUERY PLAN SELECT frequency FROM task_calendar_revisions "
                              "WHERE service_id=? AND issue_id=? ORDER BY revision DESC LIMIT 1",
                              ("kitchen", int(self.task["key"]))).fetchone()
            self.assertIn("calendar_issue_revision", plan[3])

    def test_scope_empty_and_version(self):
        old = self.info()
        for dates in [[], ["2027-01-02"], DAYS*2, ["2027-02-07"]]:
            with self.assertRaises(ValueError):
                self.save(dates)
        with self.assertRaises(PermissionError):
            mini_app.configuration(self.registry, 3001, "kitchen", MONTH, {"action": "calendar"})
        self.save([], confirm_empty=True)
        with self.assertRaises(ValueError):
            self.save(DAYS, version=old["version"])
        with self.assertRaises(task_calendar.CalendarError):
            readiness.poll_options(self.registry, "kitchen", 2027, 2)
        task = next(t for t in self.info()["tasks"] if t["name"] == "A")
        self.assertEqual(task["selected"], [])
        self.save([], frequency="every")
        self.assertTrue(readiness.poll_options(self.registry, "kitchen", 2027, 2))

    def test_mode_and_allocation(self):
        t = self.task
        mini_app.configuration(self.registry, 2001, "kitchen", MONTH, {
            "action": "task", "version": self.info()["version"], "key": t["key"],
            "frequency": "selected", "enabled": True, "min": t["people_needed"], "max": t["people_max"],
            **{k: t[k] for k in ("day_offset", "difficulty", "show_schedule_label")},
        })
        with self.assertRaises(task_calendar.CalendarError):
            readiness.poll_options(self.registry, "kitchen", 2027, 1)
        self.save(DAYS[1:])
        plan, summary = asyncio.run(schedule_plan.prepare_draft(
            self.registry, schedule_plan.free_run("kitchen", 2027, 1), None, logging.getLogger()))
        self.assertEqual(next(t for t in plan["tasks"] if t["name"] == "A")["skip_dates"], DAYS[:1])
        self.assertFalse(plan["slots"][DAYS[0]].get("A"))
        self.assertFalse(any(day.isoformat() == DAYS[0] and task == "A" for day, task, _ in summary.plan.gaps()))

    def test_approval_is_frozen_until_draft_accepted(self):
        slots = {day: {"A": ["Анна"]} for day in DAYS}
        self.registry.save_schedule_draft("kitchen", MONTH, run_id=None, dates=DAYS,
                                          tasks=[{"name": "A", "needed": 1}], slots=slots, last_served={})
        self.registry.approve_schedule_plan(2001, "kitchen", MONTH, slots, chat_id=None, message_id=None)
        with self.assertRaisesRegex(ValueError, "снятие"):
            self.save(DAYS[1:], draft=True)
        self.save(DAYS[1:], draft=True, confirm_remove=True)
        stored = self.registry.get_schedule_plan("kitchen", MONTH)
        self.assertEqual(stored["approved"], slots)
        self.assertEqual(stored["tasks"][0]["skip_dates"], DAYS[:1])
        self.assertTrue(stored["draft_changed"])
        self.assertFalse(stored["slots"][DAYS[0]].get("A"))
        self.assertNotIn("skip_dates", stored["approved_tasks"][0])
        editor = schedule_editor.execute(self.registry, 2001, "kitchen", MONTH, {"action":"load"})
        self.assertEqual(editor["tasks"][0]["skip_dates"], DAYS[:1])
        self.assertFalse(any(DAYS[0] in e for e in editor["errors"]))
        self.assertEqual(editor["version"], self.info()["editor_version"])
        self.assertTrue(schedule_plan.plan_png(self.registry, stored, working=True).startswith(b"\x89PNG"))
        preview = schedule_editor.execute(self.registry, 2001, "kitchen", MONTH, {
            "action":"view_preview", "version":editor["version"],
            "view":{"format":"text", "show_changes":False, "update":"edit", "switch":"replace"},
        })
        self.assertIn("A · Нет", preview["sample"])
        self.assertEqual(preview["source"], "Сохранённый черновик")
        self.save(DAYS, draft=True)
        recovered = self.registry.get_schedule_plan("kitchen", MONTH)
        self.assertFalse(recovered["slots"][DAYS[0]].get("A"))
        self.assertEqual(recovered["approved"], slots)
        self.assertTrue(self.info()["archive"])

    def test_explicit_approval_with_skipped_dates(self):
        def call(action, **payload):
            return schedule_editor.execute(self.registry, 2001, "kitchen", MONTH, {
                "action": action, "version": self.info()["editor_version"], **payload,
            })

        slots = {day: {"A": ["Анна"]} for day in DAYS}
        self.registry.save_schedule_draft("kitchen", MONTH, run_id=None, dates=DAYS,
                                          tasks=[{"name": "A", "needed": 1}], slots=slots, last_served={})
        self.save(DAYS[1:], draft=True, confirm_remove=True)
        with self.assertRaisesRegex(ValueError, "не нужна"):
            call("preview", operations=[{"op": "add", "day": DAYS[0], "task": "A", "new_person": "Анна"}])
        editor = call("load")
        result = call("approve", acknowledged_warnings=editor["warnings"], operations=[])
        self.assertEqual(result["status"], "approved")
        stored = self.registry.get_schedule_plan("kitchen", MONTH)
        self.assertEqual(stored["approved_tasks"][0]["skip_dates"], DAYS[:1])
        self.assertFalse(stored["approved"][DAYS[0]].get("A"))
        self.save([], confirm_empty=True)
        self.assertFalse(self.registry.get_schedule_plan("kitchen", MONTH)["draft_changed"])

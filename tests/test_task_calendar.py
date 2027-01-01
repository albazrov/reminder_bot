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
        self.assertIn("🗓 03.01\n  Нет\n", preview["sample"])
        self.assertEqual(preview["source"], "Сохранённый черновик")
        changes = schedule_editor.execute(self.registry, 2001, "kitchen", MONTH, {
            "action": "view_preview", "version": editor["version"],
            "view": {"format": "text", "show_changes": True, "update": "edit", "switch": "replace"},
        })
        self.assertNotEqual(changes["sample"], preview["sample"])
        self.assertIn("Изменения", changes["sample"])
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

    def test_calendar_keeps_anchor_validation_and_reservations(self):
        from bot.member_together import _reserved_plan
        from bot.task_rules import assignment_issues

        roles = [{"name": "A"}, {"name": "B"}, {"name": "C", "requires_any": ["A", "B"], "skip_dates": DAYS}]
        errors, warnings = assignment_issues(
            roles, {DAYS[0]: {"A": ["p"], "B": ["p"]}}, {}, complete=True)
        self.assertTrue(any("разными людьми" in error for error in errors))
        self.assertFalse(warnings)
        day = date.fromisoformat(DAYS[0])
        data = schedule_planner.PlanInput(
            dates=(day,), needed={"A": 1, "B": 1}, free={"p": frozenset({day})},
            tasks={"p": frozenset("AB")}, skipped=frozenset({(day, "A")}))
        plan = _reserved_plan(data, schedule_planner.build_plan(data), {"p": [(day, "B")]})
        self.assertEqual(plan.required(), 1)
        self.assertFalse(plan.gaps())

    def test_skipped_date_has_no_shifted_vacancy_and_no_spillover(self):
        task = {"name": "A", "needed": 1, "day": -4, "skip_dates": DAYS[:1]}
        slots = {DAYS[0]: {"A": []}}
        self.registry.save_schedule_draft("kitchen", MONTH, run_id=None, dates=DAYS[:1],
                                          tasks=[task], slots=slots, last_served={})
        plan = self.registry.get_schedule_plan("kitchen", MONTH)
        self.assertEqual(schedule_plan.covered(plan), (0, 0))
        self.assertFalse(schedule_plan.gaps(plan))
        current = schedule_plan._effective_plan_assignments(
            self.registry, plan, [], draft=True, source_sunday=DAYS[0])
        self.assertFalse(any("A" in tasks for tasks in current.values()))
        overview = schedule_plan.month_overview(self.registry, 2001, "kitchen", date(2027, 1, 1))
        self.assertIn("Нет", overview)
        self.assertNotIn("никого", overview)
        ranged = [{**task, "window": [-4, 0]}]
        self.assertFalse(list(schedule_plan._range_overview_entries(
            self.registry, plan, [], ranged, draft=True, bounds=(date(2026, 12, 1), date(2026, 12, 31)))))
        self.assertEqual(len(list(schedule_plan._range_overview_entries(
            self.registry, plan, [], ranged, draft=True))), 1)

    def test_free_days_use_month_choices_and_wait_for_unset_dates(self):
        from unittest.mock import Mock, patch

        run = schedule_plan.free_run("kitchen", 2027, 1)
        self.save(DAYS[1:])
        summary = readiness.Summary(people=[], answered={"x": []})
        with patch.object(self.registry, "plan_tasks", return_value=[{"name":"A", "needed":1, "day":0}]):
            self.assertEqual(readiness.free_days(self.registry, run, summary), DAYS[1:])
        run.update(month="2027-02", chat_id=1, id=1)
        with patch.object(readiness, "summarize", return_value=summary), \
                patch.object(self.registry, "claim_readiness_notice") as claim:
            asyncio.run(readiness.send_free_days_reminder(
                Mock(), self.registry, run, {"id":"kitchen"}, logging.getLogger()))
            claim.assert_not_called()

    def test_skipped_dates_respect_task_labels(self):
        day = DAYS[0]
        task = {"name": "Hidden", "skip_dates": [day], "needed": 1}
        for tasks in ([task], [task, {"name": "B", "needed": 1}]):
            plan = {"service_id": "kitchen", "tasks": tasks, "slots": {day: {}}, "days": {}}
            for visible in (False, True):
                plan["schedule_labels"] = {"hidden"} if visible else set()
                lines = schedule_plan.plan_day_lines(plan, day, {}, {}, (0, 0), lambda *_: "")
                self.assertIn("Нет", " ".join(lines))
                self.assertEqual("Hidden" in " ".join(lines), visible)

    def test_omissions_keep_notes_and_export_without_fake_assignments(self):
        day = DAYS[0]
        task = {"name": "A", "skip_dates": [day], "needed": 1}
        slots = {day: {"A": []}}
        plan = {"service_id": "kitchen", "month": MONTH, "dates": [day], "tasks": [task], "days": {},
                "slots": slots, "approved": None, "schedule_notes": {day: [("NOTE", "VALUE")]}}
        exported = schedule_plan.excel_rows(self.registry, plan, [])
        self.assertIn("Нет", [cell for row in exported for cell in row])
        self.assertIn("A — Нет", schedule_plan.excel_text(
            self.registry, self.registry.get_service("kitchen"), plan, []))
        emitted = set()
        lines = schedule_plan.plan_day_lines(plan, day, {}, {}, (0, 0), lambda *_: "", emitted_note_days=emitted)
        self.assertIn("NOTE — VALUE", schedule_plan.plain_text(" ".join(lines)))
        ranged = [{**task, "window": [-4, 0]}]
        entry, = schedule_plan._range_overview_entries(self.registry, plan, [], ranged, draft=True)
        self.assertIn("NOTE — VALUE", schedule_plan.plain_text(" ".join(entry.lines)))
        snapshot = {DAYS[1]: {"B": ["p"]}}
        body = schedule_plan.max_assignment_body(
            "kitchen", snapshot, {}, source_days=slots, source_tasks=[task], notes_by_day=plan["schedule_notes"])
        self.assertIn("Нет", body)
        self.assertIn("NOTE — VALUE", schedule_plan.plain_text(body))
        self.assertNotIn(day, snapshot)

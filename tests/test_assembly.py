import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from bot import assembly, draft_archive, schedule_plan
from bot.identity_rehearsal import prepare_test_catalog
from bot.posters import schedule
from bot.schedule_editor import execute, EditorConflict
from bot.service_registry import ServiceRegistry

MONTH = "2027-02"
DAYS = ["2027-02-07", "2027-02-14", "2027-02-21", "2027-02-28"]
ROLE = "Проповедь"


class AssemblyTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.r = ServiceRegistry(Path(temp.name) / "registry.sqlite3")
        self.r.initialize(1001, -10001)
        self.r.schedule_source_key = "active"
        self.tasks = schedule_plan.plan_tasks(self.r, "assembly")
        for i, name in enumerate("ABCD", 501):
            self.r.bind_service_member(1001, "assembly", name, i, tasks=[t["name"] for t in self.tasks])
        prepare_test_catalog(self.r)
        self.before = [["assembly", "2027-03-07", "* 2-я часть", "Встреча"]]
        self.r.save_schedule_notes("active", "file", self.before)
        self.r.save_schedule_draft("assembly", MONTH, run_id=None, dates=DAYS, tasks=self.tasks,
                                   slots={d: {t["name"]: [n] for t, n in zip(self.tasks, "ABC")} for d in DAYS},
                                   last_served={})
        self.state = self.call("load")

    def call(self, action, actor=1001, **kw):
        return execute(self.r, actor, "assembly", MONTH, dict(action=action, **kw))

    def apply(self, action, actor=1001, **kw):
        self.state = self.call(action, actor, version=self.state["version"], **kw)

    def test_retained_load_and_intervals(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from bot.schedule_planner import PlanInput
        weeks = tuple(map(date.fromisoformat, DAYS))
        data = PlanInput(dates=weeks, needed={"X": 1, "Y": 1},
                         tasks={k: frozenset("XY") for k in "AB"},
                         free={k: frozenset(weeks) for k in "AB"},
                         skipped=frozenset((week, "Y") for week in weeks[:-1]))
        plan = dict(run_id=None, month=MONTH, service_id="assembly", dates=DAYS, last_served={},
                    tasks=[{"name":"X"}, {"name":"Y"}], slots={d: {"X": ["A"]} for d in DAYS[:-1]})
        summary = SimpleNamespace(plan_input=data, people=[dict(name=k, key=k) for k in "AB"])
        with patch("bot.readiness.summarize", return_value=summary):
            for first, last, expected in (("A", "A", "B"), ("B", "A", "B"), ("A", "B", "A")):
                plan["slots"][DAYS[0]]["X"] = [first]
                plan["slots"][DAYS[2]]["X"] = [last]
                ops = assembly.suggest(self.r, plan, None, {}, "Y", False)
                self.assertEqual(ops, [dict(op="add", day=DAYS[3], task="Y", new_person=expected)])
                plan["slots"].pop(DAYS[1], None)

    def test_occupied_day_and_namesakes(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from bot.schedule_planner import PlanInput
        week = date.fromisoformat(DAYS[0])
        data = PlanInput(dates=(week,), needed={"X": 1, "Y": 1},
                         tasks={k: frozenset("XY") for k in "AB"},
                         free={k: frozenset({week}) for k in "AB"})
        plan = dict(run_id=None, month=MONTH, service_id="assembly", dates=DAYS[:1], last_served={},
                    tasks=[{"name":"X", "day":-6}, {"name":"Y"}], slots={DAYS[0]: {"X": ["A"]}})
        summary = SimpleNamespace(plan_input=data, people=[dict(name="Анна", key=k) for k in "AB"])
        programme = {DAYS[0]: {assembly.MAIN: [["Причастие", "Анна · №2"]]}}
        with patch("bot.readiness.summarize", return_value=summary):
            def suggest():
                return assembly.suggest(self.r, plan, None, programme, "Y", False)
            self.assertEqual([op["new_person"] for op in suggest()], ["A"])
            plan["days"] = {DAYS[0]: {"A": 0}}
            self.assertEqual(suggest(), [])
            programme.clear()
            self.assertEqual([op["new_person"] for op in suggest()], ["B"])
            plan["tasks"][1]["day"] = -6
            data.slot_dates[week, "Y", "A"] = week - timedelta(days=6)
            self.assertEqual([op["new_person"] for op in suggest()], ["B"])
            plan["days"][DAYS[0]] = {schedule_plan.task_day_key("A", "X"): 0}
            programme.update({DAYS[0]: {assembly.MAIN: [["Причастие", "Анна · №2"]]}})
            data.slot_dates[week, "Y", "B"] = week
            plan["tasks"][1].pop("day")
            self.assertEqual([op["new_person"] for op in suggest()], ["A"])

    def test_redo_prunes_removed_override_before_matching(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from bot.schedule_planner import PlanInput
        day = DAYS[0]
        week = date.fromisoformat(day)
        data = PlanInput(dates=(week,), needed={"X": 1, "Y": 1}, tasks={"A": frozenset("XY")},
                         free={"A": frozenset({week})},
                         slot_dates={(week, k, "A"): week - timedelta(days=6) for k in "XY"})
        plan = dict(run_id=None, month=MONTH, service_id="assembly", dates=[day], last_served={},
                    tasks=[{"name":k, "day":-6} for k in "XY"], slots={day: {"X": ["A"], "Y": ["A"]}},
                    days={day: {schedule_plan.task_day_key("A","X"):0}})
        with patch("bot.readiness.summarize", return_value=SimpleNamespace(plan_input=data, people=[])):
            ops = assembly.suggest(self.r, plan, None, {}, "X", True)
        self.assertEqual(ops, [dict(op="remove", day=day, task="X", person="A")])
        self.assertEqual(plan["slots"][day]["X"], ["A"])
        self.assertTrue(plan["days"][day])

    def test_partial_staffing(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from bot.schedule_planner import PlanInput
        week = date.fromisoformat(DAYS[0])
        data = PlanInput(dates=(week,), needed={"X": 2, "Y": 1},
                         tasks={k: frozenset("XY") for k in "ABC"},
                         free={k: frozenset({week}) for k in "ABC"})
        plan = dict(run_id=None, month=MONTH, service_id="assembly", dates=DAYS[:1], last_served={},
                    tasks=[{"name": k} for k in "XY"], slots={DAYS[0]: {"X": ["A"]}})
        with patch("bot.readiness.summarize", return_value=SimpleNamespace(plan_input=data, people=[])):
            ops = assembly.suggest(self.r, plan, None, {}, None, False)
        self.assertCountEqual([op["task"] for op in ops], ["X", "Y"])
        self.assertCountEqual([op["new_person"] for op in ops], ["B", "C"])

    def test_pending_programme_after_recalculation(self):
        self.apply("approve", acknowledged_warnings=self.state["warnings"])
        self.apply("create")
        self.apply("save", operations=[dict(op="programme", day=DAYS[0], task=assembly.MAIN,
                                           items=[["Причастие", ""]])])
        with self.r._connection() as db:
            db.execute("UPDATE schedule_plans SET editor_draft=0")
        state = self.call("load")
        self.assertEqual(state["status"], "draft")
        self.assertEqual(state["programme"][DAYS[0]][assembly.MAIN], [["Причастие", ""]])

    def test_delegate_draft_spelling(self):
        from unittest.mock import patch
        from bot.schedule_editor import _active_tasks
        mid = next(p["membership_id"] for p in self.state["people"] if p["name"] == "A")
        self.apply("grant", member=mid, scopes=[ROLE])
        with patch("bot.assembly.allowed", return_value=[ROLE.upper()]), patch(
            "bot.schedule_editor._active_tasks",
            side_effect=lambda *args: {**_active_tasks(*args), ROLE: ROLE.upper()},
        ):
            self.state = self.call("load", 501)
            self.assertEqual(self.state["scopes"], [ROLE])
            self.apply("save", 501, operations=[dict(op="remove", day=DAYS[0], task=ROLE, person="A")])

    def test_range_png_renders_programme_once(self):
        from unittest.mock import patch
        self.apply("save", operations=[dict(op="programme", day=DAYS[0], task=assembly.MAIN,
                                            items=[["Причастие", "Иван"]])])
        self.apply("approve", acknowledged_warnings=self.state["warnings"])
        plan = self.r.get_schedule_plan("assembly", MONTH)
        plan["tasks"] = plan["approved_tasks"] = [dict(name=ROLE, needed=1, max=1, window=[-1, 0])]
        plan["slots"] = plan["approved"] = {d: {ROLE: ["A"]} for d in DAYS}
        with patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.plan_png(self.r, plan)
        blocks = render.call_args.args[2]
        self.assertEqual(str(blocks).count("Причастие"), 1, blocks)
        self.assertIn("Иван", str(blocks))

    def test_working_text_sample_preserves_approved_programme(self):
        from bot import editor_settings
        from bot.ui import plain_text
        op = dict(op="programme", day=DAYS[1], task=assembly.SECOND, items=[["Членское", "Иван"]])
        self.apply("save", operations=[op])
        self.apply("approve", acknowledged_warnings=self.state["warnings"])
        self.apply("create")
        self.apply("save", operations=[dict(op, items=[["Членское", "Олег"], ["Молитва", ""]])])
        plan = self.r.get_schedule_plan("assembly", MONTH)
        service = self.r.get_service("assembly")
        sample = editor_settings._example(
            self.r, service, MONTH, plan, self.r.get_readiness_settings("assembly"),
            self.r.readiness_people("assembly"), dict(editor_settings._view(service), format="text")
        )["sample"]
        self.assertIn("Членское — Олег", sample)
        self.assertIn("Молитва", sample)
        self.assertNotIn("Членское — Иван", sample)
        approved = plain_text(schedule_plan.approved_publication_preview(self.r, service, plan))
        self.assertIn("Членское — Иван", approved)
        self.assertNotIn("Молитва", approved)

    def test_finish_run_reports_working_programme(self):
        import asyncio
        from datetime import timezone
        from unittest.mock import AsyncMock, Mock, patch
        from bot import readiness

        op = dict(op="programme", day=DAYS[0], task=assembly.SECOND, items=[["Прежний текст", ""]])
        self.apply("save", operations=[op])
        self.apply("approve", acknowledged_warnings=self.state["warnings"])
        self.apply("create")
        self.apply("save", operations=[dict(op, items=[["Текст черновика", ""]])])
        plan = self.r.get_schedule_plan("assembly", MONTH)
        run = dict(id=19, service_id="assembly", month=MONTH, poll_stopped=True,
                   closed_announced=True, result_sent=False)
        notify = AsyncMock(return_value=False)
        with patch.object(schedule_plan, "ensure_plan", return_value=plan), patch.object(
            readiness, "notify_admins", notify
        ):
            asyncio.run(readiness.finish_run(
                AsyncMock(), self.r, run, self.r.get_service("assembly"), timezone.utc, 1001, Mock(), 4096
            ))
        from bot.ui import plain_text
        message = plain_text(notify.await_args.args[4])
        self.assertIn("Текст черновика", message)
        self.assertNotIn("Прежний текст", message)

    def test_programme(self):
        ops = [dict(op="programme", day=DAYS[0], task=assembly.MAIN, items=[["Причастие", ""]]),
               dict(op="programme", day=DAYS[1], task=assembly.SECOND, items=[["Членское", "Иван"], ["Молитва", ""]])]
        self.apply("save", operations=ops)
        self.assertEqual(self.r.get_schedule_notes("active"), self.before)
        self.apply("approve", acknowledged_warnings=self.state["warnings"])
        self.r.save_schedule_notes("active", "updated", self.before)
        def poster():
            return list(schedule(self.r, date(2027, 2, 7)).values())
        plan = self.r.get_schedule_plan("assembly", MONTH)
        text = schedule_plan.approved_publication_preview(self.r, self.r.get_service("assembly"), plan)
        from bot.ui import plain_text
        text = plain_text(text)
        self.assertIn("Членское — Иван", text)
        self.assertEqual(text.count("Членское"), 1)
        self.assertEqual(poster(), ["причастие", "членское, молитва", "", "", "встреча"])
        self.apply("create")
        self.apply("save", operations=[dict(op, items=[]) for op in ops])
        _, request = draft_archive.prepare(self.r, 1001, "assembly", MONTH)
        draft_archive.commit(self.r, 1001, "assembly", MONTH, **request)
        self.assertEqual(poster()[0], "причастие")
        self.state = self.call("load")
        self.apply("create")
        self.apply("save", operations=[dict(op, items=[]) for op in ops])
        self.apply("approve", acknowledged_warnings=self.state["warnings"])
        self.assertEqual(poster(), ["", "", "", "", "встреча"])

    def test_disabled_delegate(self):
        mid = next(p["membership_id"] for p in self.state["people"] if p["name"] == "A")
        self.apply("grant", member=mid, scopes=[ROLE])
        with self.r._connection(notify=False) as db:
            self.assertEqual(assembly.allowed(db, 501), [ROLE])
            db.execute("UPDATE services SET enabled=0 WHERE id='assembly'")
            self.assertEqual(assembly.allowed(db, 501), [])

    def test_delegate(self):
        mid = next(p["membership_id"] for p in self.state["people"] if p["name"] == "A")
        self.apply("grant", member=mid, scopes=[ROLE])
        self.state = self.call("load", 501)
        for action in ("approve", "grant", "history", "template"):
            with self.assertRaises(PermissionError):
                self.apply(action, 501)
        with self.assertRaises(PermissionError):
            self.apply("save", 501, operations=[dict(op="remove", day=DAYS[0], task="Ведущий", person="B")])
        self.apply("save", 501, operations=[dict(op="remove", day=DAYS[0], task=ROLE, person="A")])
        proposal = self.call("suggest", 501, version=self.state["version"], task=ROLE)
        self.assertEqual(len(proposal["operations"]), 1)
        self.apply("save", 501, operations=proposal["operations"])
        self.apply("grant", member=mid, scopes=[])
        with self.assertRaises(PermissionError):
            self.call("load", 501)

    def test_partial_fill_and_stale_preview(self):
        removed = [dict(op="remove", day=day, task=ROLE, person="A") for day in DAYS]
        self.apply("save", operations=removed)
        ops = self.call("suggest", version=self.state["version"], task=ROLE)["operations"]
        self.assertEqual(len(ops), 4)
        self.assertEqual({op["task"] for op in ops}, {ROLE})
        self.assertTrue(all(op["new_person"] in ("A", "D") for op in ops))
        original = self.state["slots"]
        self.assertEqual(self.call("load")["slots"], original)
        self.r.save_schedule_notes("active", "new", self.before + [["assembly", DAYS[0], "* Причастие", ""]])
        with self.assertRaises(EditorConflict):
            self.apply("save", operations=ops)

    def test_excel_and_weekly(self):
        from datetime import datetime, timezone
        from bot.posters import Release
        from bot.posters.weekly import read_rows
        self.r.save_schedule_notes("active", "file", self.before + [
            ["assembly", DAYS[0], "* Причастие", ""], ["assembly", DAYS[0], "* 2-я часть", "Членское"]])
        self.state = self.call("load")
        self.apply("approve", acknowledged_warnings=self.state["warnings"])
        release = Release(datetime(2027, 2, 5, 18, tzinfo=timezone.utc))
        expected = schedule(self.r, release.start)
        self.assertEqual(expected[release.start], "причастие, членское")
        self.assertEqual(read_rows(self.r.path, release), expected)
        self.r.initialize(1001, -10001)
        with self.r._connection() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
        self.assertEqual(schedule(self.r, release.start), expected)

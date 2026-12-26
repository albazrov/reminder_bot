import html
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from bot import schedule_plan, ui
from bot.excel_parser import RosterMember, ServiceAssignment, ServiceEvent
from bot.max_api import schedule_message_parts
from bot.replacement import assign_replacement
from bot.service_registry import ServiceRegistry
from tests.test_max_api import mock_max
from tests.test_schedule_plan import LOG, TZ, fake_bot


DAY = "2027-01-03"
NEXT = "2027-01-10"
NOTE = "* 2-я часть — нет, * Начало — 10:00 <зал> & вход, * Перерыв"
HTML_NOTE = f"<i>{html.escape(NOTE)}</i>"


class ScheduleTextNotesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        registry = self.registry = ServiceRegistry(Path(directory.name) / "registry.sqlite3")
        registry.initialize(1001, -10001)
        registry.sync_service_rosters({"assembly": [
            RosterMember("Павел", ("Ведущий",)), RosterMember("Иван", ("Ведущий",)),
        ]})
        registry.set_responsible_contact(1001, "assembly", "Ведущий", "Павел", 501)
        self.plan = registry.import_excel_plan(
            1001, "assembly", "2027-01", dates=[DAY, NEXT],
            tasks=[{"name": "Ведущий", "needed": 1, "max": 1}],
            slots={DAY: {"Ведущий": ["Павел"]}, NEXT: {"Ведущий": ["Иван"]}}, days={},
        )
        registry.schedule_source_key = "current"
        registry.save_schedule_notes("other", "1", [["assembly", DAY, "Чужой файл", ""]])
        registry.save_schedule_notes("current", "2", [
            ["assembly", DAY, "2-я часть", "нет"],
            ["assembly", DAY, "Начало", "10:00\n<зал> & вход"],
            ["assembly", DAY, "Перерыв", ""],
            ["sound", DAY, "Чужое служение", ""],
            ["assembly", "2027-02-07", "Чужой месяц", ""],
        ])

    def preview(self):
        return schedule_plan.approved_publication_preview(
            self.registry, self.registry.get_service("assembly"), self.plan,
        )

    def test_graph_plan_and_preview_have_one_italic_line_under_its_date(self):
        visible = schedule_plan.visible_schedule(self.registry, self.plan)
        summary = schedule_plan.plan_summary(self.registry, self.plan, None)
        for text in (
            self.preview(), schedule_plan.plan_text("Собрание", visible, summary, TZ),
            schedule_plan.month_overview(self.registry, 1001, "assembly", date.fromisoformat(DAY)),
        ):
            plain = ui.plain_text(text)
            self.assertIn(f"Павел\n{NOTE}\n\n🗓 10.01", plain)
            self.assertNotIn("Чуж", plain)
            rendered = "".join(ui.render_screen_chunks(text))
            self.assertEqual(rendered.count("<i>"), 1)
            self.assertIn(HTML_NOTE, rendered)
        self.assertNotIn("schedule_notes", self.plan)

    def test_no_source_or_different_service_skips_notes_without_reading_workbook(self):
        with patch.object(self.registry, "get_schedule_notes", side_effect=AssertionError):
            shown = schedule_plan.visible_schedule(self.registry, {"service_id": "sound"})
            self.assertNotIn("schedule_notes", shown)
            del self.registry.schedule_source_key
            self.assertNotIn("<i>", "".join(ui.render_screen_chunks(self.preview())))

    def test_import_preview_uses_candidate_even_when_it_has_no_notes(self):
        for notes in ((), (ServiceAssignment("Вход", "с тыла", is_informational=True),)):
            event = ServiceEvent("assembly", date.fromisoformat(DAY), (
                ServiceAssignment("Ведущий", "Павел"), *notes,
            ))
            candidate = schedule_plan.excel_plan(self.registry, "assembly", 2027, 1, [event])
            shown = schedule_plan.visible_schedule(
                self.registry, {**candidate, "service_id": "assembly", "month": "2027-01"},
                notes_by_day=candidate["schedule_notes"],
            )
            text = "\n".join(schedule_plan.excel_preview_lines(shown, [], (0, 0)))
            self.assertNotIn("2-я часть", ui.plain_text(text))
            self.assertEqual("* Вход — с тыла" in ui.plain_text(text), bool(notes))
            self.assertNotIn("Вход", candidate["slots"][DAY])
        self.assertIn(NOTE, ui.plain_text(self.preview()))

    def test_weekly_notes_follow_their_own_date_group(self):
        plan = {
            "service_id": "assembly",
            "tasks": [{"name": "Ведущий"}, {"name": "Проповедь", "day": 1}],
            "slots": {DAY: {"Ведущий": ["Павел"], "Проповедь": ["Иван"]}},
            "schedule_notes": {DAY: [("Начало", "10:00")], "2027-01-04": [("Зал", "2")]},
        }
        lines = schedule_plan.plan_day_lines(plan, DAY, {}, {}, (0, 0), lambda *_: "")
        plain = ui.plain_text("\n".join(lines))
        self.assertIn("Павел\n* Начало — 10:00\n  пн 04.01", plain)
        self.assertTrue(plain.endswith("Иван\n* Зал — 2"))

    def test_shared_actual_date_note_is_emitted_once_per_render_without_mutating_the_plan(self):
        registry = self.registry
        summary = schedule_plan.plan_summary(registry, self.plan, None)
        notes = {"2027-01-05": [("Вход", "слева")], NEXT: [("Начало", "10:00")]}
        plan = {
            **self.plan, "days": {DAY: {"Павел": 2}, NEXT: {"Иван": -5}},
            "schedule_notes": dict(notes),
        }
        for _ in range(2):
            for text in (
                schedule_plan.plan_text("Собрание", plan, summary, TZ),
                schedule_plan.publication_text(registry.get_service("assembly"), plan, summary.people, update=False),
            ):
                plain = ui.plain_text(text)
                self.assertEqual(plain.count("* Вход (05.01) — слева"), 1)
                self.assertEqual(plain.count("* Начало (10.01) — 10:00"), 1)
        self.assertEqual(plan["schedule_notes"], notes)

    def test_explicit_sunday_keeps_window_assignments_actual_notes(self):
        plan = {
            "service_id": "assembly",
            "tasks": [{"name": "Ведущий"}, {"name": "Проповедь", "day": 0}],
            "slots": {DAY: {"Ведущий": ["Павел"], "Проповедь": ["Иван"]}},
            "days": {DAY: {"Павел": -4}},
            "schedule_notes": {"2026-12-30": [("Вход", "слева")], DAY: [("Обед", "")]},
        }
        lines = schedule_plan.plan_day_lines(plan, DAY, {}, {}, (-4, 0), lambda *_: "")
        plain = ui.plain_text("\n".join(lines))
        self.assertIn("Павел (ср 30.12)\n* Вход (30.12) — слева\n  вс 03.01", plain)
        self.assertTrue(plain.endswith("Иван\n* Обед"))
        self.assertEqual(plain.count("* Обед"), 1)

    def test_overview_and_max_include_only_source_and_actual_days_when_all_tasks_moved(self):
        registry = self.registry
        registry.save_schedule_notes("current", "moved", [
            ["assembly", DAY, "Обед", "12:00"],
            ["assembly", "2027-01-05", "Вход", "слева"],
            ["assembly", "2027-01-06", "Посторонняя дата", ""],
            ["assembly", NEXT, "Постороннее воскресенье", ""],
            ["assembly", "2026-12-27", "Посторонний месяц", ""],
        ])
        plan = registry.import_excel_plan(
            1001, "assembly", "2027-01", dates=[DAY], tasks=self.plan["tasks"],
            slots={DAY: {"Ведущий": ["Павел"]}}, days={DAY: {"Павел": 2}},
            approved_slot_days={DAY: {"Ведущий": {"Павел": 2}}},
        )
        shown = schedule_plan.visible_schedule(registry, plan)
        assignments = schedule_plan._max_schedule_assignments(registry, shown, registry.readiness_people("assembly"))
        for text in (
            schedule_plan.month_overview(registry, 1001, "assembly", date.fromisoformat(DAY)),
            schedule_plan.max_assignment_body(
                "assembly", assignments, {}, notes_by_day=shown["schedule_notes"], source_days=shown["approved"],
            ),
        ):
            plain = ui.plain_text(text)
            self.assertIn("🗓 вс 03.01\n* Обед — 12:00\n\n🗓 вт 05.01", plain)
            self.assertIn("Павел\n* Вход — слева", plain)
            self.assertNotIn("Посторон", plain)
            self.assertEqual(plain.count("* Обед"), 1)
        self.assertNotIn(DAY, assignments)

    async def replacement_overview(self, *plans):
        from bot.app import _apply_event_replacements
        from tests.test_service_screens import ServiceScreensTest

        screens = ServiceScreensTest()
        self.addCleanup(screens.doCleanups)
        screens.setUp()
        screens.now = datetime(2027, 1, 1, 12, tzinfo=TZ)
        screens.context.service_registry = self.registry
        people = self.registry.readiness_people("assembly")
        events = [event for plan in plans for event in schedule_plan.plan_events(plan, people)]
        screens.context.load_upcoming_service_events.return_value = _apply_event_replacements(events, self.registry)
        dates = await screens.press("service:service_replace:assembly")
        button = next(item for item in screens.buttons(dates) if ":week:" in item.callback_data)
        return screens.text(await screens.press(button.callback_data))

    async def test_replacements_include_the_source_sunday_of_a_shifted_assignment(self):
        self.registry.save_schedule_notes("current", "shift", [
            ["assembly", DAY, "Обед", "12:00"],
            ["assembly", "2027-01-05", "Вход", "слева"],
            ["assembly", NEXT, "Другая неделя", ""],
        ])
        plan = self.registry.import_excel_plan(
            1001, "assembly", "2027-01", dates=[DAY], tasks=self.plan["tasks"],
            slots={DAY: {"Ведущий": ["Павел"]}}, days={DAY: {"Павел": 2}},
        )
        text = await self.replacement_overview(plan)
        self.assertIn("* Обед (03.01) — 12:00", text)
        self.assertIn("* Вход (05.01) — слева", text)
        self.assertNotIn("Другая неделя", text)

    async def test_replacements_keep_december_source_when_january_uses_a_window(self):
        previous = "2026-12-27"
        self.registry.save_schedule_notes("current", "mixed", [
            ["assembly", previous, "Обед", "12:00"],
            ["assembly", "2027-01-02", "Вход", "слева"],
            ["assembly", DAY, "Другая неделя", ""],
        ])
        december = self.registry.import_excel_plan(
            1001, "assembly", previous[:7], dates=[previous], tasks=self.plan["tasks"],
            slots={previous: {"Ведущий": ["Павел"]}}, days={previous: {"Павел": 6}},
        )
        january = self.registry.import_excel_plan(
            1001, "assembly", NEXT[:7], dates=[NEXT],
            tasks=[{"name": "Ведущий", "needed": 1, "max": 1, "window": [-4, 0]}],
            slots={NEXT: {"Ведущий": ["Иван"]}}, days={},
        )
        text = await self.replacement_overview(december, january)
        self.assertIn("* Обед (27.12) — 12:00", text)
        self.assertIn("* Вход (02.01) — слева", text)
        self.assertNotIn("Другая неделя", text)

    async def test_replacements_show_shared_and_unshifted_notes_once(self):
        self.registry.save_schedule_notes("current", "shared", [
            ["assembly", DAY, "Обед", "12:00"],
            ["assembly", "2027-01-05", "Вход", "слева"],
            ["assembly", NEXT, "Зал", "первый"],
        ])
        plan = self.registry.import_excel_plan(
            1001, "assembly", "2027-01", dates=[DAY, NEXT],
            tasks=[{"name": "Ведущий", "needed": 1, "max": 2, "window": [-5, 2]}],
            slots={DAY: {"Ведущий": ["Павел"]}, NEXT: {"Ведущий": ["Иван", "Павел"]}},
            days={DAY: {"Павел": 2}, NEXT: {"Иван": -5, "Павел": 0}},
        )
        # A legacy approval only has personal days. Reapproval freezes the
        # dates, so both weeks now have a separate heading for 05.01.
        for fixed in (False, True):
            if fixed:
                plan = self.registry.approve_schedule_without_publication(
                    1001, "assembly", "2027-01", expected_version=self.registry.schedule_plan_version(plan),
                )
            text = await self.replacement_overview(plan)
            for label in ("Обед", "Вход", "Зал"):
                self.assertEqual(text.count("* " + label), 1, text)
            self.assertLess(text.index("* Обед"), text.index("Иван"))
            self.assertGreater(text.index("* Зал"), text.index("Иван"))

    async def test_replacement_on_a_shared_date_keeps_each_weeks_own_notes(self):
        self.registry.save_schedule_notes("current", "substitute", [
            ["assembly", DAY, "Обед", "12:00"],
            ["assembly", "2027-01-05", "Вход", "слева"],
            ["assembly", NEXT, "Зал", "первый"],
        ])
        plan = self.registry.import_excel_plan(
            1001, "assembly", "2027-01", dates=[DAY, NEXT],
            tasks=[{"name": "Ведущий", "needed": 1, "max": 1, "window": [-5, 2]}],
            slots={DAY: {"Ведущий": ["Павел"]}, NEXT: {"Ведущий": ["Иван"]}},
            days={DAY: {"Павел": 2}, NEXT: {"Иван": -5}},
        )
        plan = self.registry.approve_schedule_without_publication(
            1001, "assembly", "2027-01", expected_version=self.registry.schedule_plan_version(plan),
        )
        for old, substitute, first, second in (
            ("Иван", "Новый", "Павел", "Новый"),
            ("Павел", "Иван", "Иван", "Новый"),
            ("Новый", "Иван", "Иван", "Иван"),
        ):
            self.assertTrue(self.registry.set_replacement(
                "assembly", "2027-01-05", "Ведущий", old, substitute, None, "", "admin", 1001, expect_current=True,
            ))
            text = await self.replacement_overview(plan)
            for label in ("Обед", "Вход", "Зал"):
                self.assertEqual(text.count("* " + label), 1, text)
            self.assertLess(text.index(first), text.index("* Обед"))
            if first != second:
                self.assertLess(text.index("* Обед"), text.index(second))
            self.assertGreater(text.index("* Зал"), text.index(second))

    def test_month_overview_deduplicates_visible_dates_across_adjacent_plans(self):
        previous = "2026-12-27"
        for start, finish, shared, ranged, visible in (
            (5, -2, "2027-01-01", True, True),
            (5, -2, "2027-01-01", False, True),
            (3, -4, "2026-12-30", True, False),
        ):
            with self.subTest(shared=shared, ranged=ranged):
                self.registry.save_schedule_notes("current", "adjacent", [["assembly", shared, "Вход", "слева"]])
                for day, offset, name in ((previous, start, "Павел"), (DAY, finish, "Иван")):
                    task = {"name": "Ведущий", "needed": 1, "max": 1}
                    if day == previous or ranged:
                        task["window"] = [-4, 6 if visible else 3]
                    self.registry.import_excel_plan(
                        1001, "assembly", day[:7], dates=[day], tasks=[task],
                        slots={day: {"Ведущий": [name]}}, days={day: {name: offset}},
                    )
                text = ui.plain_text(schedule_plan.month_overview(
                    self.registry, 1001, "assembly", date.fromisoformat(DAY),
                ))
                self.assertEqual("Павел" in text, visible, text)
                self.assertIn("Иван", text)
                self.assertEqual(text.count("* Вход"), 1, text)

    def test_import_preview_keeps_saved_notes_for_assignments_on_an_adjacent_sheet(self):
        registry = self.registry
        registry.set_service_task_day(1001, "assembly", "Ведущий", -4)
        registry.save_schedule_notes("current", "old", [
            ["assembly", "2026-12-30", "Декабрь", "сохранено"],
            ["assembly", DAY, "Январь", "устарело"],
        ])
        events = [
            ServiceEvent("assembly", date(2026, 12, 30), (
                ServiceAssignment("Ведущий", "Павел"),
                ServiceAssignment("Декабрь", "не подтверждено", is_informational=True),
            )),
            ServiceEvent("assembly", date.fromisoformat(DAY), (
                ServiceAssignment("Проповедь", "Иван"),
                ServiceAssignment("Январь", "обновлено", is_informational=True),
            )),
        ]
        candidate = schedule_plan.excel_plan(registry, "assembly", 2027, 1, events)
        shown = {**candidate, "service_id": "assembly", "month": "2027-01"}
        text = ui.plain_text("\n".join(schedule_plan.excel_preview_lines(shown, [], (0, 0))))
        self.assertIn("Павел\n* Декабрь — сохранено", text)
        self.assertIn("* Январь — обновлено", text)
        self.assertNotIn("не подтверждено", text)
        self.assertNotIn("устарело", text)
        self.confirm_notes(candidate["schedule_notes"])
        self.assertEqual(registry.get_schedule_notes("current"), [
            ["assembly", "2026-12-30", "Декабрь", "сохранено"],
            ["assembly", DAY, "Январь", "обновлено"],
        ])

    def test_png_pairs_notes_with_actual_days_even_when_sunday_is_empty(self):
        registry = self.registry
        registry.save_schedule_notes("current", "notes", [
            ["assembly", "2026-12-30", "Подготовка", "9:00"],
            ["assembly", DAY, "Начало", "10:00"],
            ["assembly", "2027-01-04", "Зал", "2"],
        ])
        plan = registry.import_excel_plan(
            1001, "assembly", "2027-01", dates=[DAY],
            tasks=[{"name": "Ведущий", "needed": 1, "max": 2}],
            slots={DAY: {"Ведущий": ["Павел", "Иван"]}}, days={},
            approved_slot_days={DAY: {"Ведущий": {"Павел": -4, "Иван": 1}}},
        )
        with patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.plan_png(registry, plan)
        rows = render.call_args.args[2][0][1]
        self.assertEqual(rows, [
            ["(30.12)", "Павел"], ["* Подготовка (30.12)", "9:00"], ["* Начало", "10:00"],
            ["(04.01)", "Иван"], ["* Зал (04.01)", "2"],
        ])
        wed, sun, mon = date(2026, 12, 30), date.fromisoformat(DAY), date(2027, 1, 4)
        self.assertEqual(render.call_args.kwargs["row_days"], [[[wed, wed, sun, mon, mon]]])
        self.assertEqual(render.call_args.kwargs["row_tasks"], [[["ведущий", None, None, "ведущий", None]]])

    def test_png_repeats_neither_a_shared_date_note_nor_a_sunday_note(self):
        registry = self.registry
        registry.save_schedule_notes("current", "notes", [
            ["assembly", DAY, "Начало", "10:00"], ["assembly", "2027-01-05", "Вход", "слева"],
        ])
        plan = registry.import_excel_plan(
            1001, "assembly", "2027-01", dates=[DAY, NEXT],
            tasks=[{"name": "Ведущий", "needed": 1, "max": 2}],
            slots={DAY: {"Ведущий": ["Павел", "Иван"]}, NEXT: {"Ведущий": ["Иван"]}}, days={},
            approved_slot_days={DAY: {"Ведущий": {"Павел": 0, "Иван": 2}}, NEXT: {"Ведущий": {"Иван": -5}}},
        )
        with patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.plan_png(registry, plan)
        rows = [row for _, block in render.call_args.args[2] for row in block]
        self.assertEqual(rows[1], ["* Начало", "10:00"])
        self.assertEqual(rows.count(["* Начало", "10:00"]), 1)
        self.assertEqual(rows.count(["* Вход (05.01)", "слева"]), 1)

    def test_single_column_range_png_keeps_both_the_actual_and_sunday_notes(self):
        self.registry.save_schedule_notes("current", "notes", [
            ["assembly", "2026-12-30", "Подготовка", "9:00"], ["assembly", DAY, "Обед", ""],
        ])
        plan = {
            "service_id": "assembly", "month": "2027-01", "dates": [DAY], "approved": None,
            "tasks": [{"name": "Ведущий", "needed": 1, "window": [-4, 0]}],
            "slots": {DAY: {"Ведущий": ["Павел"]}}, "days": {DAY: {"Павел": -4}},
        }
        with patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.plan_png(self.registry, plan)
        rows = render.call_args.args[2][0][1]
        self.assertEqual(rows, [["Павел"], ["* Подготовка (30.12) 9:00"], ["* Обед"]])
        wed, sun = date(2026, 12, 30), date.fromisoformat(DAY)
        self.assertEqual(render.call_args.kwargs["row_days"], [[[wed, wed, sun]]])
        self.assertEqual(render.call_args.kwargs["row_tasks"], [[["ведущий", None, None]]])

    def test_shifted_person_keeps_actual_and_sunday_notes_together(self):
        for settings in ({"window": [-4, 0]}, {"day": None}, {"day": -4}):
            plan = {
                "service_id": "assembly", "month": "2027-01", "dates": [DAY],
                "tasks": [{"name": "Ведущий", "needed": 1, **settings}],
                "slots": {DAY: {"Ведущий": ["Павел"]}}, "days": {DAY: {"Павел": -4}},
                "schedule_notes": {"2026-12-30": [("Подготовка", "9:00")], DAY: [("Обед", "")]},
            }
            expected = ui.italic("* Подготовка (30.12) — 9:00, * Обед (03.01)")
            self.assertIn(expected, schedule_plan.plan_day_lines(plan, DAY, {}, {}, (0, 0), lambda *_: ""))
            self.assertIn(expected, schedule_plan.excel_preview_lines(plan, [], (0, 0)))

    def confirm_notes(self, notes):
        self.plan = self.registry.import_excel_plan(
            1001, "assembly", "2027-01", dates=self.plan["dates"], tasks=self.plan["tasks"],
            slots=self.plan["slots"], days=self.plan["days"], excel_schedule_notes=notes,
        )

    def test_confirmation_replaces_only_this_sources_assembly_month_and_clears_removed_notes(self):
        registry = self.registry
        other_rows = registry.get_schedule_notes("current")[-2:]
        notes = {DAY: [("Вход", "слева")], "2027-02-07": [("Соседний лист", "")]}
        self.confirm_notes(notes)
        self.assertEqual(registry.get_schedule_notes("current"), [
            *other_rows, ["assembly", DAY, "Вход", "слева"],
        ])
        self.assertEqual(registry.get_schedule_notes("other"), [["assembly", DAY, "Чужой файл", ""]])
        self.assertIn("* Вход — слева", ui.plain_text(self.preview()))
        with patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.plan_png(registry, self.plan)
        self.assertIn(["* Вход", "слева"], render.call_args.args[2][0][1])
        with registry._connection() as db:
            digest = db.execute("SELECT digest FROM schedule_notes WHERE source_key='current'").fetchone()[0]
        self.assertTrue(digest.startswith("partial:"))
        self.confirm_notes({})
        self.assertEqual(registry.get_schedule_notes("current"), other_rows)
        self.assertNotIn("<i>", "".join(ui.render_screen_chunks(self.preview())))

    def test_failed_import_rolls_back_notes_and_initial_import_can_create_the_cache(self):
        registry = self.registry
        before = registry.get_schedule_notes("current")
        notes = {DAY: [("Подготовка", "9:00")]}
        with patch.object(registry, "_audit", side_effect=RuntimeError("failed")), self.assertRaises(RuntimeError):
            self.confirm_notes(notes)
        self.assertEqual(registry.get_schedule_notes("current"), before)
        registry.schedule_source_key = "new-source"
        self.confirm_notes(notes)
        self.assertIn("* Подготовка — 9:00", ui.plain_text(self.preview()))
        self.assertEqual(registry.get_schedule_notes("current"), before)

    async def test_changed_note_invalidates_preview_before_posting(self):
        preview = self.preview()
        self.registry.save_schedule_notes("current", "3", [])
        bot = fake_bot()
        with self.assertRaisesRegex(ValueError, "График изменился"):
            await schedule_plan.publish(
                bot, self.registry, self.registry.get_service("assembly"), self.plan, 1001,
                LOG, 4096, approved_only=True, expected_text=preview,
            )
        bot.send_message.assert_not_awaited()

    async def test_telegram_and_max_escape_html_and_max_keeps_notes_after_replacement(self):
        registry, bot = self.registry, fake_bot()
        self.plan = registry.import_excel_plan(
            1001, "assembly", "2027-01", dates=[DAY, NEXT], tasks=self.plan["tasks"],
            slots=self.plan["slots"], days={NEXT: {"Иван": 2}},
            approved_slot_days={NEXT: {"Ведущий": {"Иван": 2}}},
        )
        registry.save_schedule_notes("current", "moved", [
            *registry.get_schedule_notes("current"), ["assembly", NEXT, "Встреча", "10:00"],
        ])
        client, session, _ = mock_max()
        registry.max_client = client
        registry.redeem_max_link_code(registry.issue_max_link_code(1001, "assembly"), -9001, "Чат")
        await client.deliver(registry, LOG)
        session.request.reset_mock()
        service = registry.get_service("assembly")
        await schedule_plan.publish(
            bot, registry, service, self.plan, 1001, LOG, 4096, approved_only=True, expected_text=self.preview(),
        )
        telegram = bot.send_message.await_args.args[1]
        self.assertIn(HTML_NOTE, telegram)
        self.assertIn("tg://user?id=501", telegram)
        self.assertTrue(await assign_replacement(
            bot, registry, service, date.fromisoformat(DAY), "Ведущий", "Павел", {"name": "Иван"},
            source="admin", actor_id=1001, admin_actor_id=1001, logger=LOG, report_limit=4096,
        ))
        self.assertEqual(session.request.call_count, 2)
        for call in session.request.call_args_list:
            body = call.kwargs["json"]
            self.assertEqual(body["format"], "html")
            self.assertIn(HTML_NOTE, body["text"])
            self.assertEqual(body["text"].count("* Встреча"), 1)
            self.assertNotIn("tg://", body["text"])
            self.assertNotIn("\x00", body["text"])

    def test_long_italic_lines_keep_their_format_when_split(self):
        value = "&" * 4100
        marker = ui.italic(value)
        self.assertEqual(ui.visible_units(marker), len(value))
        telegram = ui.render_screen_chunks(marker)
        maximum = [ui.escape_rich_text(part) for part in schedule_message_parts(marker)]
        for chunks in (telegram, maximum):
            self.assertTrue(all(chunk.startswith("<i>") and chunk.endswith("</i>") for chunk in chunks))
            self.assertEqual("".join(chunk[3:-4] for chunk in chunks), html.escape(value))
        self.assertLessEqual(max(map(ui.visible_units, maximum)), 4000)
        mixed = ui.italic("📌" * 1900 + "&" * 195)
        for part in schedule_message_parts(mixed):
            self.assertLessEqual(ui.visible_units(ui.escape_rich_text(part)), 4000)

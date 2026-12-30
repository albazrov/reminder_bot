import asyncio
import copy
import logging
import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from bot import app
from bot.admin_report import report_text
from bot.assignment_fields import (
    AssignmentFieldResolutionError, assignment_field, resolve_assignment_fields,
)
from bot.event_notes import EventNoteResolutionError
from bot.replacement import finish_replacement
from bot.presentation import personal_schedule_lines
from bot.service_registry import (
    ADMIN_REPORT_FIELDS, GENERAL_GROUP_TEMPLATE_FIELDS, PERSONAL_TEMPLATE_FIELDS,
    ReplacementResolutionError, ServiceRegistry, validate_notification_template,
)
from bot.ui import plain_text, render_screen_chunks


LOG = logging.getLogger("test-assignment-fields")
SUNDAY = date(2027, 1, 3)
TZ = ZoneInfo("Europe/Moscow")


class AssignmentFieldsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.registry = ServiceRegistry(self.path / "registry.sqlite3")
        self.registry.initialize(1001, -10001)
        self.registry.set_group_chat(1001, "sound", -10002, enabled=True)
        self.registry.set_service_task_enabled(1001, "sound", "спевка", True)
        for service, task, name, user in (
            ("sound", "звук", "A", 501), ("sound", "сборка", "B", 502),
            ("sound", "спевка", "C", 503), ("order", "старший", "D", 504),
            ("order", "в смене", "E", 505),
        ):
            self.registry.set_responsible_contact(1001, service, task, name, user)
        self.plan("sound", {"звук": ["A"], "сборка": ["B"], "спевка": ["C"]},
                  {"спевка": -3})
        self.plan("order", {"старший": ["D"], "в смене": ["E"]})
        for service in ("sound", "order"):
            for task in self.registry.list_service_tasks(service):
                self.registry.set_service_task_schedule_label(1001, service, task["name"], True)
        self.credentials = SimpleNamespace(admin_tg_id=1001, yandex_public_url="unused")

    def plan(self, service, slots, offsets=None, *, sunday=SUNDAY, approve=True):
        offsets = offsets or {}
        key = sunday.isoformat()
        tasks = [
            {"name": name, "needed": 1, "max": 1, "day": offsets.get(name, 0)}
            for name in slots
        ]
        self.registry.save_schedule_draft(
            service, key[:7], run_id=None, dates=[key], tasks=tasks,
            slots={key: slots}, last_served={},
        )
        if approve:
            return self.registry.approve_schedule_plan(
                1001, service, key[:7], {key: slots},
                chat_id=None, message_id=None,
                approved_slot_days={
                    key: {task: {person: offsets.get(task, 0) for person in people}
                          for task, people in slots.items()},
                },
            )

    def resolve(self, template="{week_task_assignments}", *,
                cutoff=date(2026, 12, 31), event=SUNDAY, task=None):
        return resolve_assignment_fields(
            self.registry, "sound", event, template, cutoff, task,
        )

    def test_catalog_fields_select_the_approved_issue_in_the_requested_service(self):
        from bot.identity_rehearsal import prepare_test_catalog

        prepare_test_catalog(self.registry)
        def issue_id(sid, name):
            return next(int(t["key"]) for t in self.registry.task_picker_rows(sid) if t["name"] == name)
        current = issue_id("order", "старший")
        strong = assignment_field("order", "старший", issue_id=current)
        old = assignment_field("order", "старший")
        self.assertIn(f":i{current:x}]", strong)
        self.assertEqual(list(self.resolve(strong).services.values()), list(self.resolve(old).services.values()))
        self.assertIn("D", next(iter(self.resolve(strong).services.values())))
        with self.assertRaises(AssignmentFieldResolutionError):
            self.resolve(assignment_field("order", "старший", issue_id=issue_id("sound", "звук")))
        with self.assertRaises(AssignmentFieldResolutionError):
            self.resolve("{service_assignments[order:iffffffffffffffff]}")

    def test_week_uses_actual_dates_today_and_order_without_mutation(self):
        before = copy.deepcopy(self.registry.get_schedule_plan("sound", "2027-01"))
        text = plain_text(self.resolve().week)
        self.assertIn("спевка — 31.12 — C", text)
        self.assertIn("звук — A", text)
        self.assertNotIn("03.01", text)
        self.assertIn("LINK:501:", self.resolve().week)
        self.assertNotIn("@", text)
        self.assertLess(text.index("звук"), text.index("сборка"))
        self.assertNotIn("спевка", plain_text(self.resolve(cutoff=date(2027, 1, 1)).week))
        self.assertEqual(self.resolve(cutoff=date(2027, 1, 4)).week, "")
        self.assertEqual(self.registry.get_schedule_plan("sound", "2027-01"), before)

    def test_grouped_fields_honor_source_visibility_and_keep_other_day(self):
        self.plan("sound", {"звук": ["A", "Guest"], "спевка": ["C"]}, {"спевка": -3})
        template = "{week_task_assignments} " + assignment_field("sound") + assignment_field("order", "старший")
        visible = self.resolve(template)
        self.assertEqual(plain_text(visible.week).count("звук"), 1)
        self.assertIn("звук\n• A\n• Guest", plain_text(visible.week))
        self.registry.set_service_task_schedule_label(1001, "sound", "звук", False)
        self.registry.set_service_task_schedule_label(1001, "order", "старший", False)
        hidden = self.resolve(template)
        self.assertNotIn("звук", plain_text(hidden.week))
        self.assertIn("• A\n• Guest", plain_text(hidden.week))
        self.assertIn("31.12", plain_text(hidden.week))
        self.assertNotIn("звук", hidden.services["sound"])
        self.assertEqual(next(v for k, v in hidden.services.items() if k.startswith("order:")), "D")
        self.assertNotEqual(visible.state, hidden.state)

    def test_grouping_keeps_distinct_people_with_the_same_display_name(self):
        self.registry.set_responsible_contact(1001, "sound", "звук", "Guest", 999)
        for name in ("A", "Guest"):
            self.registry.set_service_member_short_name(1001, "sound", name, "Same")
        self.plan("sound", {"звук": ["A", "Guest"]})
        fields = self.resolve(assignment_field("sound"))
        self.assertEqual(fields.services["sound"].count("Same"), 2)
        self.assertEqual(fields.services["sound"].count("звук"), 1)

    def test_legacy_fields_keep_original_person_rows_and_headings(self):
        self.plan("sound", {"звук": ["A", "Guest"]})
        def render():
            return resolve_assignment_fields(
                self.registry, "sound", SUNDAY,
                "{week_task_assignments} {service_assignments[sound]}",
                date(2026, 12, 31), legacy_layout=True,
            )
        fields = render()
        for value in (fields.dated_week, fields.dated_services["sound"]):
            self.assertEqual(plain_text(value).splitlines(), [
                "🎚️ звук — 03.01.2027 — A", "🎚️ звук — 03.01.2027 — Guest",
            ])
        self.registry.set_service_task_schedule_label(1001, "sound", "звук", False)
        hidden = render()
        self.assertEqual(hidden.week, fields.week)
        self.assertEqual(hidden.services, fields.services)
        self.assertEqual(hidden.dated_week, fields.dated_week)
        self.assertEqual(hidden.dated_services, fields.dated_services)

    def test_manual_preview_is_invalidated_by_visibility_change(self):
        before = self.preview("{task_assignments}", manual=True)
        self.registry.set_service_task_schedule_label(1001, "sound", "звук", False)
        after = self.preview("{task_assignments}", manual=True)
        self.assertNotEqual(before["schedule_state"], after["schedule_state"])
        self.assertIn("звук", before["text"])
        self.assertNotIn("звук", after["text"])

    def test_max_dates_weekly_and_referenced_assignments(self):
        fields = self.resolve("{week_task_assignments} {service_assignments[sound]}")
        for text in (fields.dated_week, fields.dated_services["sound"]):
            self.assertIn("звук — 03.01.2027 — A", plain_text(text))
            self.assertIn("спевка — 31.12.2026 — C", plain_text(text))

    def test_week_in_task_reminder_includes_all_local_tasks(self):
        text = self.resolve(event=date(2026, 12, 31), task="спевка").week
        for name in ("звук", "сборка", "спевка"):
            self.assertIn(name, text)

    def test_explicit_source_week_resolves_without_event_on_anchor(self):
        result = resolve_assignment_fields(
            self.registry, "sound", date(2026, 12, 30),
            "{week_task_assignments}", date(2026, 12, 30),
            source_sunday=SUNDAY.isoformat(),
        )
        self.assertIn("звук — 03.01 — A", plain_text(result.week))
        self.assertIn("спевка — 31.12 — C", plain_text(result.week))

    def test_range_window_remains_visible_after_start_and_fixed_dates_keep_cutoff(self):
        self.registry.set_responsible_contact(
            1001, "sound", "звук", "B", 506,
        )
        sunday = "2026-11-01"
        slots = {sunday: {"звук": ["A", "B"]}}
        tasks = [{
            "name": "звук", "needed": 1, "max": 1,
            "window": [-3, 1], "default_day": -3,
        }]
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=[sunday],
            tasks=tasks, slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", slots, chat_id=None, message_id=None,
            approved_slot_days={sunday: {"звук": {"A": -3, "B": -5}}},
            approved_fixed_days={sunday: {"звук": {"B": -5}}},
        )

        result = resolve_assignment_fields(
            self.registry, "sound", date(2026, 10, 30),
            "{week_task_assignments} {service_assignments[sound]}", date(2026, 10, 30),
            source_sunday=sunday,
        )
        text = plain_text(result.week)

        self.assertIn("29.10 (чт) – 02.11 (пн)", text)
        self.assertIn("A", text)
        self.assertNotIn("B", text)
        self.assertIn("29.10 (чт) – 02.11 (пн) — A", plain_text(result.dated_services["sound"]))
        self.assertIn("29.10 (чт) – 02.11 (пн) — A", plain_text(result.services["sound"]))

    def test_flexible_replacement_does_not_become_a_fixed_assignment(self):
        self.registry.set_responsible_contact(
            1001, "sound", "звук", "B", 506,
        )
        self.registry.set_responsible_contact(
            1001, "sound", "звук", "C", 507,
        )
        sunday = "2026-11-01"
        slots = {sunday: {"звук": ["A", "B"]}}
        tasks = [{
            "name": "звук", "needed": 1, "max": 1,
            "window": [-3, 1], "default_day": -3,
        }]
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=[sunday],
            tasks=tasks, slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", slots, chat_id=None, message_id=None,
            approved_slot_days={sunday: {"звук": {"A": -3, "B": -3}}},
            approved_fixed_days={sunday: {"звук": {"A": -3}}},
        )
        self.registry.set_replacement(
            "sound", "2026-10-29", "звук", "B", "C",
            507, "", "admin", 1001,
        )

        result = resolve_assignment_fields(
            self.registry, "sound", date(2026, 10, 29),
            "{week_task_assignments} {service_assignments[sound]}", date(2026, 10, 29),
            source_sunday=sunday,
        )
        text = plain_text(result.week)

        self.assertIn("звук — A", text)
        self.assertIn("звук — 29.10 (чт) – 02.11 (пн) — C", text)
        self.assertIn("звук — 29.10 (чт) – 02.11 (пн) — C", plain_text(result.dated_services["sound"]))
        self.assertIn("звук — 29.10.2026 — A", plain_text(result.dated_services["sound"]))
        self.assertIn("29.10 (чт) – 02.11 (пн) — C", plain_text(result.services["sound"]))

    def test_referenced_external_substitute_keeps_only_the_fixed_date(self):
        sunday = "2026-11-01"
        slots = {sunday: {"звук": ["A"]}}
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=[sunday],
            tasks=[{"name": "звук", "needed": 1, "max": 1, "window": [-3, 1], "default_day": -3}],
            slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", slots, chat_id=None, message_id=None,
            approved_slot_days={sunday: {"звук": {"A": -3}}},
            approved_fixed_days={sunday: {"звук": {"A": -3}}},
        )
        self.registry.set_replacement(
            "sound", "2026-10-29", "звук", "A", "Гость", 699, "", "admin", 1001,
        )
        for cutoff_day in (29, 30):
            with self.subTest(cutoff_day=cutoff_day):
                fields = resolve_assignment_fields(
                    self.registry, "order", date(2026, 10, 29), "{service_assignments[sound]}",
                    date(2026, 10, cutoff_day), source_sunday=sunday,
                )
                if cutoff_day == 29:
                    self.assertIn("звук — 29.10.2026 — Гость", plain_text(fields.dated_services["sound"]))
                    self.assertIn("звук — Гость", plain_text(fields.services["sound"]))
                else:
                    self.assertEqual(fields.dated_services["sound"], "")

    def test_fixed_replacement_into_flexible_assignee_preserves_both_dates(self):
        self.registry.set_responsible_contact(1001, "sound", "звук", "B", 506)
        sunday = "2026-11-01"
        slots = {sunday: {"звук": ["A", "B"]}}
        tasks = [{
            "name": "звук", "needed": 1, "max": 2,
            "window": [-3, 1], "default_day": -3,
        }]
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=[sunday],
            tasks=tasks, slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", slots, chat_id=None, message_id=None,
            approved_slot_days={sunday: {"звук": {"A": -3, "B": -3}}},
            approved_fixed_days={sunday: {"звук": {"A": -3}}},
        )
        self.registry.set_replacement(
            "sound", "2026-10-29", "звук", "A", "B", 506, "", "admin", 1001,
        )
        before_cutoff = resolve_assignment_fields(
            self.registry, "sound", date(2026, 10, 29),
            "{week_task_assignments} {service_assignments[sound]}", date(2026, 10, 29),
            source_sunday=sunday,
        )
        self.assertEqual(plain_text(before_cutoff.services["sound"]).count(" — B"), 2)
        self.assertEqual(before_cutoff.dated_services["sound"].count(" — B"), 2)
        self.assertIn("звук — B", plain_text(before_cutoff.week))
        self.assertIn(
            "звук — 29.10 (чт) – 02.11 (пн) — B", plain_text(before_cutoff.week),
        )
        result = resolve_assignment_fields(
            self.registry, "sound", date(2026, 10, 29),
            "{week_task_assignments}", date(2026, 10, 30),
            source_sunday=sunday,
        )
        text = plain_text(result.week)
        self.assertIn("звук — 29.10 (чт) – 02.11 (пн) — B", text)
        self.assertNotIn("звук — 29.10 — B", text)

    def test_approved_snapshot_ignores_draft_and_changed_personal_day(self):
        expected = self.resolve()
        self.plan("sound", {"звук": ["B"], "спевка": []}, approve=False)
        self.registry.set_service_member_day(1001, "sound", "C", 2)
        self.registry.set_service_task_enabled(1001, "sound", "спевка", False)
        self.assertEqual(self.resolve(), expected)

    def test_unassigned_hidden_and_unbound_person_still_shown(self):
        self.plan("sound", {"звук": ["Guest"], "сборка": [], "спевка": []})
        text = plain_text(self.resolve().week)
        self.assertIn("звук — Guest", text)
        self.assertNotIn("сборка", text)
        self.assertNotIn("спевка", text)
        self.assertNotIn("не назначен", text)

    def test_other_services_all_or_selected_tasks_and_no_draft_fallback(self):
        all_fields = assignment_field("order")
        one_field = assignment_field("order", "старший")
        result = self.resolve(all_fields + "\n" + one_field)
        self.assertIn("в смене", result.services["order"])
        one = next(value for key, value in result.services.items() if ":" in key)
        self.assertIn("старший", one)
        self.assertNotIn("в смене", one)
        self.assertEqual(self.resolve(assignment_field("kitchen")).services, {"kitchen": ""})
        self.assertIn("нет утверждённого", self.resolve(assignment_field("kitchen")).warnings[0])

    def test_cross_service_date_and_state_change_together(self):
        template = assignment_field("order", "старший")
        before = self.resolve(template)
        self.plan("order", {"старший": ["D"]}, {"старший": 2})
        after = self.resolve(template)
        self.assertNotEqual(before.services, after.services)
        self.assertNotEqual(before.state, after.state)
        self.assertEqual(next(iter(after.services.values())), "⭐ старший — 05.01 — D")

    def test_week_link_and_non_sunday_date_format(self):
        value = self.resolve().week
        self.assertIn("LINK:501:", value)
        self.assertIn("LINK:503:", value)
        self.assertIn("спевка — 31.12 — C", plain_text(value))
        self.assertNotIn("@", plain_text(value))
        self.assertNotIn("2027", plain_text(value))
        rendered = render_screen_chunks(value)[0]
        self.assertIn('<a href="tg://user?id=501">A</a>', rendered)
        self.assertIn('<a href="tg://user?id=503">C</a>', rendered)
        self.assertNotIn("@", rendered)

    def test_week_shows_id_links_without_usernames_or_changing_other_service(self):
        self.registry.set_responsible_contact(
            1001, "sound", "звук", "A", 501, username="sound_user",
        )
        self.registry.set_responsible_contact(
            1001, "sound", "спевка", "C", 503, username="rehearsal_user",
        )
        self.registry.set_responsible_contact(
            1001, "order", "старший", "D", 504, username="other_user",
        )
        result = self.resolve("{week_task_assignments}\n" + assignment_field("order"))
        rendered = render_screen_chunks(result.week)[0]
        self.assertIn('<a href="tg://user?id=501">A</a>', rendered)
        self.assertIn('спевка — 31.12 — <a href="tg://user?id=503">C</a>', rendered)
        self.assertIn('<a href="tg://user?id=502">B</a>', rendered)
        self.assertNotIn("@other_user", result.services["order"])
        self.assertNotIn("LINK:", result.services["order"])
        self.assertEqual(self.resolve(assignment_field("sound")).services["sound"].count("@"), 0)

    def test_week_username_change_does_not_change_rendered_state(self):
        before = self.resolve()
        self.registry.set_responsible_contact(
            1001, "sound", "звук", "A", 501, username="new_user",
        )
        after = self.resolve()
        self.assertEqual(before.state, after.state)
        self.assertEqual(plain_text(before.week), plain_text(after.week))
        self.assertNotIn("@new_user", after.week)

    def test_week_replacement_uses_substitute_id_link_without_username(self):
        self.registry.set_responsible_contact(
            1001, "sound", "сборка", "B", 502, username="substitute",
        )
        self.registry.set_replacement(
            "sound", SUNDAY.isoformat(), "звук", "A", "B",
            telegram_id=502, username="substitute", source="admin", created_by=1001,
        )
        text = render_screen_chunks(self.resolve().week)[0]
        self.assertIn('звук — <a href="tg://user?id=502">B</a>', text)
        self.assertNotIn("@substitute", text)
        self.assertNotIn(">A</a>", text)

    def test_week_external_replacement_uses_saved_identity_without_username(self):
        self.registry.set_replacement(
            "sound", SUNDAY.isoformat(), "звук", "A", "External <name>",
            telegram_id=699, username="external", source="admin", created_by=1001,
        )
        before = self.resolve()
        text = render_screen_chunks(before.week)[0]
        self.assertIn(
            'звук — <a href="tg://user?id=699">External &lt;name&gt;</a>',
            text,
        )
        self.assertNotIn(">A</a>", text)
        with self.registry._connection() as connection:
            connection.execute(
                "UPDATE service_replacements SET username = 'updated' "
                "WHERE service_id = 'sound' AND old_name = 'A'",
            )
        after = self.resolve()
        self.assertIn("External <name>", plain_text(after.week))
        self.assertEqual(before.state, after.state)
        other = self.resolve(assignment_field("sound")).services["sound"]
        self.assertIn("External <name>", other)
        self.assertNotIn("@updated", other)
        self.assertNotIn("LINK:", other)

    def test_week_external_replacement_chain_keeps_final_identity(self):
        self.registry.set_replacement(
            "sound", SUNDAY.isoformat(), "звук", "A", "External",
            telegram_id=699, username="external", source="admin", created_by=1001,
        )
        self.registry.set_replacement(
            "sound", SUNDAY.isoformat(), "звук", "External", "Final",
            telegram_id=700, username="final", source="admin", created_by=1001,
        )
        text = render_screen_chunks(self.resolve().week)[0]
        self.assertIn('звук — <a href="tg://user?id=700">Final</a>', text)
        self.assertNotIn("@external", text)

    def test_external_replacement_keeps_each_dates_saved_label(self):
        self.registry.set_replacement(
            "sound", date(2026, 12, 31).isoformat(), "спевка", "C", "Old Name",
            telegram_id=699, username="old_user", source="admin", created_by=1001,
        )
        self.registry.set_replacement(
            "sound", SUNDAY.isoformat(), "звук", "A", "New Name",
            telegram_id=699, username="new_user", source="admin", created_by=1001,
        )
        text = render_screen_chunks(self.resolve().week)[0]
        self.assertIn('спевка — 31.12 — <a href="tg://user?id=699">Old Name</a>', text)
        self.assertIn('звук — <a href="tg://user?id=699">New Name</a>', text)

    def test_external_replacement_on_two_dates_keeps_both_mentions(self):
        for day, task, original in (
            (date(2026, 12, 31), "спевка", "C"),
            (SUNDAY, "звук", "A"),
        ):
            self.registry.set_replacement(
                "sound", day.isoformat(), task, original, "External",
                telegram_id=699, username="external", source="admin", created_by=1001,
            )
        text = render_screen_chunks(self.resolve().week)[0]
        self.assertIn('спевка — 31.12 — <a href="tg://user?id=699">External</a>', text)
        self.assertIn('звук — <a href="tg://user?id=699">External</a>', text)

    def test_external_replacement_for_two_people_is_shown_once_without_username(self):
        self.plan("sound", {"звук": ["A", "B"]})
        for original, username in (("A", "old_user"), ("B", "new_user")):
            self.registry.set_replacement(
                "sound", SUNDAY.isoformat(), "звук", original, "External",
                telegram_id=699, username=username, source="poll", created_by=1001,
            )
        value = self.resolve().week
        text = render_screen_chunks(value)[0]
        self.assertEqual(text.count('tg://user?id=699'), 1)
        self.assertIn('External</a>', text)
        self.assertNotIn('@new_user', text)
        self.assertNotIn('@old_user', text)

    def test_week_unlinked_username_and_html_are_rendered_safely(self):
        self.plan("sound", {"звук": ["Guest <name>"]})
        original_people = self.registry.readiness_people

        def people(service):
            result = original_people(service)
            if service == "sound":
                result.append({
                    "key": "Guest <name>", "name": "Guest <name>",
                    "username": "guest", "telegram_id": None, "tasks": ["звук"],
                })
            return result

        with patch.object(self.registry, "readiness_people", side_effect=people):
            text = render_screen_chunks(self.resolve().week)[0]
        self.assertIn("Guest &lt;name&gt;", text)
        self.assertNotIn("@guest", text)
        self.assertNotIn("tg://user", text)

    def test_week_namesakes_keep_exact_identity_and_escape_names(self):
        self.registry.set_responsible_contact(
            1001, "sound", "звук", "Same <name>", 601, username="first",
        )
        self.registry.set_responsible_contact(
            1001, "sound", "сборка", "Same <name>", 602, username="second",
        )
        with self.registry._connection() as connection:
            connection.execute(
                "UPDATE responsible_contacts SET telegram_id = 601, username = 'first' "
                "WHERE service_id = 'sound' AND task = 'звук' AND name = 'Same <name>'",
            )
        people = {
            person["telegram_id"]: person["key"]
            for person in self.registry.readiness_people("sound")
        }
        self.plan("sound", {"звук": [people[601]], "сборка": [people[602]]})
        text = render_screen_chunks(self.resolve().week)[0]
        self.assertIn('<a href="tg://user?id=601">Same &lt;name&gt;</a>', text)
        self.assertIn('<a href="tg://user?id=602">Same &lt;name&gt;</a>', text)

    def test_namesakes_keep_exact_identity_and_safe_mentions(self):
        self.registry.set_responsible_contact(
            1001, "order", "старший", "Same <name>", 601, username="first",
        )
        self.registry.set_responsible_contact(
            1001, "order", "в смене", "Same <name>", 602, username="second",
        )
        with self.registry._connection() as connection:
            connection.execute(
                "UPDATE responsible_contacts SET telegram_id = 601, username = 'first' "
                "WHERE service_id = 'order' AND task = 'старший' AND name = 'Same <name>'",
            )
        people = {
            person["telegram_id"]: person["key"]
            for person in self.registry.readiness_people("order")
        }
        self.plan("order", {
            "старший": [people[601]], "в смене": [people[602]],
        })
        value = next(iter(self.resolve(
            assignment_field("order", "старший"),
        ).services.values()))
        self.assertNotIn("LINK:601:", value)
        self.assertNotIn("LINK:602:", value)
        rendered = render_screen_chunks(value)[0]
        self.assertIn("&lt;name&gt;", rendered)
        self.assertNotIn("@first", rendered)
        self.assertNotIn("@second", rendered)

    def test_post_sunday_and_frozen_slot_dates_stay_in_same_block(self):
        self.plan("sound", {"звук": ["A"], "спевка": ["C"]}, {"спевка": 2})
        value = self.resolve(cutoff=date(2027, 1, 4))
        self.assertNotIn("звук", value.week)
        self.assertIn("05.01", value.week)
        on_day = self.resolve(event=date(2027, 1, 5), task="спевка", cutoff=date(2027, 1, 4))
        self.assertIn("спевка — C", plain_text(on_day.week))
        self.assertNotIn("05.01", on_day.week)

    def test_unapproved_source_appearing_changes_state_but_unrelated_source_does_not(self):
        template = assignment_field("kitchen")
        before = self.resolve(template).state
        self.plan("order", {"старший": ["D"], "в смене": []})
        self.assertEqual(self.resolve(template).state, before)
        self.plan("kitchen", {"старший": ["Guest"]})
        self.assertNotEqual(self.resolve(template).state, before)

    def test_replacements_and_midnight_change_state(self):
        template = assignment_field("order", "старший")
        before = self.resolve(template)
        self.registry.set_replacement(
            "order", SUNDAY.isoformat(), "старший", "D", "E",
            telegram_id=505, username="", source="admin", created_by=1001,
        )
        after = self.resolve(template)
        self.assertIn("E", next(iter(after.services.values())))
        self.assertNotIn("LINK:", next(iter(after.services.values())))
        self.assertNotEqual(after.state, before.state)
        self.assertNotEqual(after.state, self.resolve(
            template, cutoff=date(2027, 1, 1),
        ).state)

    def test_overlapping_week_dates_keep_replacements_in_their_source_block(self):
        first, second = "2027-01-03", "2027-01-10"
        slots = {first: {"старший": ["D"]}, second: {"старший": ["E"]}}
        self.registry.save_schedule_draft(
            "order", "2027-01", run_id=None, dates=[first, second],
            tasks=[{"name": "старший", "needed": 1, "day": 2}],
            slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, "order", "2027-01", slots, chat_id=None, message_id=None,
            approved_slot_days={
                first: {"старший": {"D": 2}}, second: {"старший": {"E": -5}},
            },
        )
        for old, new in (
            ("E", "Other"), ("Other", "Other final"),
            ("D", "Substitute"), ("Substitute", "Final"),
        ):
            self.registry.set_replacement(
                "order", "2027-01-05", "старший", old, new, telegram_id=None,
                username="", source="admin", created_by=1001,
            )
        value = next(iter(self.resolve(assignment_field("order")).services.values()))
        self.assertIn("старший — 05.01 — Final", plain_text(value))
        self.assertNotIn("Other", value)
        self.assertNotIn("Substitute", value)
        self.assertNotIn("E —", plain_text(value))

    def test_reapproval_supersedes_older_replacement_without_old_person(self):
        self.registry.set_replacement(
            "order", SUNDAY.isoformat(), "старший", "D", "Substitute",
            telegram_id=None, username="", source="admin", created_by=1001,
        )
        self.plan("order", {"старший": ["E"]})
        value = next(iter(self.resolve(assignment_field("order")).services.values()))
        self.assertNotIn("Substitute", value)
        self.assertIn("старший — E", plain_text(value))

    def test_reapproval_supersedes_older_replacement_when_old_person_remains(self):
        self.registry.set_replacement(
            "order", SUNDAY.isoformat(), "старший", "D", "Substitute",
            telegram_id=None, username="", source="admin", created_by=1001,
        )
        self.plan("order", {"старший": ["D"]})
        value = next(iter(self.resolve(assignment_field("order")).services.values()))
        self.assertIn("старший — D", plain_text(value))
        self.assertNotIn("Substitute", value)

    def test_excel_approval_supersedes_older_replacement(self):
        self.registry.set_replacement(
            "order", SUNDAY.isoformat(), "старший", "D", "Substitute",
            telegram_id=None, username="", source="admin", created_by=1001,
        )
        day = SUNDAY.isoformat()
        self.registry.import_excel_plan(
            1001, "order", day[:7], dates=[day],
            tasks=[{"name": "старший", "needed": 1, "max": 1, "day": 0}],
            slots={day: {"старший": ["D"]}}, days={},
            approved_slot_days={day: {"старший": {"D": 0}}},
        )
        self.assertEqual(self.registry.list_replacements("order", day), [])

    def test_reapproval_is_consistent_in_reminders_reports_and_personal_schedule(self):
        day = SUNDAY.isoformat()
        self.registry.set_replacement(
            "order", day, "старший", "D", "Substitute",
            telegram_id=None, username="", source="admin", created_by=1001,
        )
        self.plan("order", {"старший": ["E"]})
        raw = {}
        with patch("bot.app._saved_note_events", return_value=[]):
            assignments = asyncio.run(app._load_service_task_assignments(
                self.credentials, self.path, TZ, "order", LOG, only_date=SUNDAY,
                services=self.registry.service_catalog(), registry=self.registry,
                raw_out=raw, require_approved_plan=True,
            ))
        self.assertEqual(set(assignments["старший"]["names"]), {"E"})
        report = plain_text(report_text(
            self.registry, self.registry.get_service("order"), SUNDAY, raw, 1001, 4096,
        ))
        self.assertIn("E", report)
        self.assertNotIn("Substitute", report)
        events, _ = app._bot_plan_events(
            self.registry, SUNDAY, SUNDAY, service_id="order",
        )
        events = app._apply_event_replacements(
            [event for event in events if event.event_date == SUNDAY], self.registry,
        )
        self.assertTrue(personal_schedule_lines(events, {("order", "старший", "E")}, {}))
        self.assertFalse(personal_schedule_lines(
            events, {("order", "старший", "Substitute")}, {},
        ))

    def test_stale_replacement_screen_cannot_add_removed_person_after_reapproval(self):
        self.plan("order", {"старший": ["E"]})
        saved = self.registry.set_replacement(
            "order", SUNDAY.isoformat(), "старший", "D", "Substitute",
            telegram_id=None, username="", source="admin", created_by=1001,
            expect_current=True,
        )
        self.assertFalse(saved)
        self.assertEqual(self.registry.list_replacements("order", SUNDAY.isoformat()), [])

    def test_new_replacement_after_reapproval_applies_and_history_is_retained(self):
        self.registry.set_replacement(
            "order", SUNDAY.isoformat(), "старший", "D", "First",
            telegram_id=None, username="", source="admin", created_by=1001,
        )
        self.plan("order", {"старший": ["D"]})
        self.registry.set_replacement(
            "order", SUNDAY.isoformat(), "старший", "D", "Second",
            telegram_id=None, username="", source="admin", created_by=1001,
        )
        value = next(iter(self.resolve(assignment_field("order")).services.values()))
        self.assertIn("старший — Second", plain_text(value))
        self.assertNotIn("First", value)
        with self.registry._connection(notify=False) as connection:
            history = connection.execute(
                "SELECT new_name, source_sunday FROM service_replacement_history "
                "WHERE service_id=? AND event_date=? AND task=?",
                ("order", SUNDAY.isoformat(), "старший"),
            ).fetchall()
        self.assertEqual([(row["new_name"], row["source_sunday"]) for row in history],
                         [("First", SUNDAY.isoformat())])

    def test_new_replacement_can_continue_an_unambiguous_legacy_chain(self):
        self.registry.set_replacement(
            "order", SUNDAY.isoformat(), "старший", "D", "First",
            telegram_id=None, username="", source="admin", created_by=1001,
        )
        with self.registry._connection() as connection:
            connection.execute(
                "UPDATE service_replacements SET source_sunday=NULL "
                "WHERE service_id=? AND event_date=?", ("order", SUNDAY.isoformat()),
            )
        saved = self.registry.set_replacement(
            "order", SUNDAY.isoformat(), "старший", "First", "Second",
            telegram_id=None, username="", source="admin", created_by=1001,
            expect_current=True,
        )
        self.assertTrue(saved)
        value = next(iter(self.resolve(assignment_field("order")).services.values()))
        self.assertIn("старший — Second", plain_text(value))
        self.assertNotIn("First", value)

    def test_legacy_replacement_schema_migrates_without_losing_rows(self):
        path = self.path / "legacy.sqlite3"
        with sqlite3.connect(path) as connection:
            connection.execute(
                "CREATE TABLE service_replacements ("
                "service_id TEXT NOT NULL, event_date TEXT NOT NULL, "
                "task TEXT NOT NULL, old_name TEXT NOT NULL, new_name TEXT NOT NULL, "
                "telegram_id INTEGER, username TEXT NOT NULL, source TEXT NOT NULL, "
                "created_by INTEGER, created_at TEXT NOT NULL, "
                "PRIMARY KEY (service_id, event_date, task, old_name))"
            )
            connection.execute(
                "INSERT INTO service_replacements VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("order", SUNDAY.isoformat(), "старший", "D", "E", None,
                 "", "admin", 1001, "2026-01-01T00:00:00+00:00"),
            )
        path.chmod(0o600)
        registry = ServiceRegistry(path)
        registry.initialize(1001, -10001)
        registry.initialize(1001, -10001)
        with registry._connection(notify=False) as connection:
            row = connection.execute(
                "SELECT old_name, new_name, source_sunday FROM service_replacements"
            ).fetchone()
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        self.assertEqual(tuple(row), ("D", "E", None))
        self.assertEqual(integrity, "ok")

    def test_poll_started_before_reapproval_cannot_apply_result(self):
        self.registry.create_replacement_poll(
            "old-poll", "order", SUNDAY.isoformat(), "старший", "D", 504,
            -10002, 0, None, "2027-01-02T00:00:00+00:00",
        )
        poll = self.registry.get_replacement_poll("old-poll")
        self.plan("order", {"старший": ["D"]})
        bot = SimpleNamespace(send_message=AsyncMock(), stop_poll=AsyncMock())
        result = asyncio.run(finish_replacement(
            bot, self.registry, poll,
            {"name": "Substitute", "telegram_id": None, "username": ""},
            source="admin", actor_id=1001, admin_actor_id=1001,
            tz=TZ, logger=LOG, report_limit=4096,
        ))
        self.assertFalse(result)
        self.assertEqual(self.registry.list_replacements("order", SUNDAY.isoformat()), [])
        self.assertEqual(self.registry.get_replacement_poll("old-poll")["filled"], 1)
        self.assertTrue(any("устарел" in call.args[1] for call in bot.send_message.await_args_list))

    def test_poll_started_after_approval_can_apply_result(self):
        self.registry.create_replacement_poll(
            "new-poll", "order", SUNDAY.isoformat(), "старший", "D", 504,
            -10002, 0, None, "2027-01-02T00:00:00+00:00",
        )
        poll = self.registry.get_replacement_poll("new-poll")
        bot = SimpleNamespace(send_message=AsyncMock(), stop_poll=AsyncMock())
        with patch("bot.replacement._announce_replacement", new=AsyncMock(return_value=[])):
            result = asyncio.run(finish_replacement(
                bot, self.registry, poll,
                {"name": "Substitute", "telegram_id": None, "username": ""},
                source="admin", actor_id=1001, admin_actor_id=1001,
                tz=TZ, logger=LOG, report_limit=4096,
            ))
        self.assertTrue(result)
        self.assertEqual(
            self.registry.list_replacements("order", SUNDAY.isoformat())[0]["new_name"],
            "Substitute",
        )

    def test_stale_poll_without_votes_does_not_leave_unfilled_request(self):
        self.registry.create_replacement_poll(
            "stale-empty", "order", SUNDAY.isoformat(), "старший", "D", 504,
            -10002, 0, None, "2027-01-02T00:00:00+00:00",
        )
        poll = self.registry.get_replacement_poll("stale-empty")
        self.plan("order", {"старший": ["D"]})
        bot = SimpleNamespace(send_message=AsyncMock(), stop_poll=AsyncMock())
        result = asyncio.run(finish_replacement(
            bot, self.registry, poll, None, source="poll", actor_id=None,
            admin_actor_id=1001, tz=TZ, logger=LOG, report_limit=4096,
        ))
        self.assertFalse(result)
        self.assertEqual(self.registry.get_replacement_poll("stale-empty")["filled"], 1)
        self.assertTrue(any("устарел" in call.args[1] for call in bot.send_message.await_args_list))

    def test_other_month_replacement_chain_does_not_leak_into_selected_week(self):
        self.plan("order", {"старший": ["D"]}, {"старший": -3})
        self.plan("order", {"старший": ["E"]}, {"старший": 4}, sunday=date(2026, 12, 27))
        for old, new in (("E", "Other"), ("Other", "Other final")):
            self.registry.set_replacement(
                "order", "2026-12-31", "старший", old, new, telegram_id=None,
                username="", source="admin", created_by=1001,
            )
        value = next(iter(self.resolve(assignment_field("order")).services.values()))
        self.assertIn("старший — 31.12 — D", plain_text(value))
        self.assertNotIn("Other", value)

    def test_overlapping_month_events_apply_replacement_only_to_its_block(self):
        day = date(2026, 12, 31)
        self.plan("order", {"старший": ["D"]}, {"старший": -3})
        self.plan("order", {"старший": ["E"]}, {"старший": 4},
                  sunday=date(2026, 12, 27))
        self.registry.set_replacement(
            "order", day.isoformat(), "старший", "E", "Other",
            telegram_id=None, username="", source="admin", created_by=1001,
        )
        events, _ = app._bot_plan_events(self.registry, day, day, service_id="order")
        events = [event for event in events if event.event_date == day]
        result = app._apply_event_replacements(events, self.registry)
        self.assertCountEqual(
            [row.name for event in result for row in event.assignments
             if row.task == "старший"],
            ["D", "Other"],
        )

    def test_legacy_replacement_cannot_be_attributed_to_remaining_neighbor(self):
        day = "2026-12-31"
        self.plan("order", {"старший": ["D"]}, {"старший": -3})
        self.plan("order", {"старший": ["E"]}, {"старший": 4},
                  sunday=date(2026, 12, 27))
        self.registry.set_replacement(
            "order", day, "старший", "E", "Other",
            telegram_id=None, username="", source="admin", created_by=1001,
        )
        with self.registry._connection() as connection:
            connection.execute(
                "UPDATE service_replacements SET source_sunday=NULL "
                "WHERE service_id=? AND event_date=?", ("order", day),
            )
        self.plan("order", {"старший": ["E"]}, {"старший": 0},
                  sunday=date(2026, 12, 27))
        with self.assertRaises(ReplacementResolutionError):
            self.registry.list_replacements("order", day)

    def test_new_namesake_in_neighboring_week_does_not_get_replaced(self):
        day = "2026-12-31"
        self.plan("order", {"старший": ["D"]}, {"старший": -3})
        self.plan("order", {"старший": ["E"]}, {"старший": 4},
                  sunday=date(2026, 12, 27))
        self.registry.set_replacement(
            "order", day, "старший", "D", "Other",
            telegram_id=None, username="", source="admin", created_by=1001,
        )
        self.plan("order", {"старший": ["D"]}, {"старший": 4},
                  sunday=date(2026, 12, 27))
        with self.assertRaises(ReplacementResolutionError):
            self.registry.list_replacements("order", day)

        from bot.schedule_editor import execute
        self.registry.set_service_enabled(1001, "order", True)
        self.plan("order", {"старший": ["E"]}, sunday=date(2027, 2, 7), approve=False)
        self.assertEqual(execute(self.registry, 1001, "order", "2027-02", {"action": "load"})["status"], "draft")

    def test_editor_summary_keeps_overlapping_sundays_separate(self):
        from bot.schedule_editor import execute
        self.registry.set_service_enabled(1001, "order", True)
        self.plan("order", {"старший": ["D"]}, {"старший": 1}, sunday=date(2027, 1, 31))
        self.plan("order", {"старший": ["E"]}, {"старший": -6}, sunday=date(2027, 2, 7))
        self.registry.set_replacement("order", "2027-02-01", "старший", "E", "Other",
                                      None, "", "admin", 1001)
        self.plan("order", {"старший": ["F"]}, {"старший": -6}, sunday=date(2027, 2, 7), approve=False)
        result = execute(self.registry, 1001, "order", "2027-02", {"action": "load"})
        self.assertEqual(result["current_dates"], {"D": ["2027-02-01"], "F": ["2027-02-01"]})

    def test_legacy_replacement_cannot_be_attributed_if_other_month_disappeared(self):
        day = "2026-12-31"
        self.plan("order", {"старший": ["D"]}, {"старший": -3})
        self.plan("order", {"старший": ["E"]}, {"старший": 4},
                  sunday=date(2026, 12, 27))
        self.registry.set_replacement(
            "order", day, "старший", "E", "Other",
            telegram_id=None, username="", source="admin", created_by=1001,
        )
        with self.registry._connection() as connection:
            connection.execute(
                "UPDATE service_replacements SET source_sunday=NULL "
                "WHERE service_id=? AND event_date=?", ("order", day),
            )
            connection.execute(
                "UPDATE schedule_plans SET approved_json=NULL "
                "WHERE service_id=? AND month=?", ("order", "2026-12"),
            )
        with self.assertRaises(ReplacementResolutionError):
            self.registry.list_replacements("order", day)

    def test_legacy_replacement_is_inactive_when_all_possible_months_reapproved(self):
        day = "2026-12-31"
        self.plan("order", {"старший": ["D"]}, {"старший": -3})
        self.plan("order", {"старший": ["E"]}, {"старший": 4},
                  sunday=date(2026, 12, 27))
        self.registry.set_replacement(
            "order", day, "старший", "E", "Other",
            telegram_id=None, username="", source="admin", created_by=1001,
        )
        with self.registry._connection() as connection:
            connection.execute(
                "UPDATE service_replacements SET source_sunday=NULL "
                "WHERE service_id=? AND event_date=?", ("order", day),
            )
        self.plan("order", {"старший": ["D"]}, {"старший": -3})
        self.plan("order", {"старший": ["E"]}, {"старший": 4},
                  sunday=date(2026, 12, 27))
        self.assertEqual(self.registry.list_replacements("order", day), [])

    def test_namesakes_in_overlapping_blocks_fail_explicitly_for_ambiguous_replacement(self):
        people = [
            {"key": f"Twin · {user}", "name": "Twin", "telegram_id": user,
             "tasks": ["старший"], "username": ""}
            for user in (601, 602)
        ]
        first, second = "2027-01-03", "2027-01-10"
        slots = {
            first: {"старший": [people[0]["key"]]},
            second: {"старший": [people[1]["key"]]},
        }
        self.registry.save_schedule_draft(
            "order", "2027-01", run_id=None, dates=[first, second],
            tasks=[{"name": "старший", "needed": 1, "day": 2}],
            slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, "order", "2027-01", slots, chat_id=None, message_id=None,
            approved_slot_days={
                first: {"старший": {people[0]["key"]: 2}},
                second: {"старший": {people[1]["key"]: -5}},
            },
        )
        with self.assertRaisesRegex(ValueError, "неделю замены"):
            self.registry.set_replacement(
                "order", "2027-01-05", "старший", "Twin", "Guest", telegram_id=None,
                username="", source="admin", created_by=1001,
            )

    def test_plain_namesake_assignment_without_replacement_remains_unlinked(self):
        people = [
            {"key": f"Twin · {user}", "name": "Twin", "telegram_id": user,
             "tasks": ["старший"], "username": ""}
            for user in (601, 602)
        ]
        self.plan("order", {"старший": ["Twin"]})
        reader = self.registry.readiness_people
        with patch.object(
            self.registry, "readiness_people",
            side_effect=lambda source: people if source == "order" else reader(source),
        ):
            result = self.resolve(assignment_field("order"))
            preview = self.preview(assignment_field("order"))
        self.assertIn("старший — Twin", result.services["order"])
        self.assertNotIn("LINK:", result.services["order"])
        self.assertTrue(preview["has_data"], preview)

    def test_strict_group_only_grammar_and_stable_task_token(self):
        field = assignment_field("order", "старший")
        for allowed in (GENERAL_GROUP_TEMPLATE_FIELDS,):
            validate_notification_template(field, allowed, "Test")
            validate_notification_template("{week_task_assignments}", allowed, "Test")
        for allowed in (ADMIN_REPORT_FIELDS, PERSONAL_TEMPLATE_FIELDS):
            for value in (field, "{week_task_assignments}"):
                with self.assertRaises(ValueError):
                    validate_notification_template(value, allowed, "Test")
        for value in (
            "{service_assignments[order].name}", "{service_assignments[order]!r}",
            "{service_assignments[order]:>5}", "{service_assignments[order:bad]}",
            "{service_assignments[order][x]}", "{service_assignments}",
        ):
            with self.assertRaises(ValueError):
                validate_notification_template(value, GENERAL_GROUP_TEMPLATE_FIELDS, "Test")
        with patch("bot.service_registry.task_token", return_value="0" * 10):
            with self.assertRaisesRegex(ValueError, "неоднозначна"):
                self.resolve("{service_assignments[order:" + "0" * 10 + "]}")
        with self.assertRaisesRegex(ValueError, "удалена"):
            self.resolve(assignment_field("order", "Нет такой задачи"))

    def test_old_fields_do_not_read_database(self):
        with patch.object(self.registry, "get_schedule_plan", side_effect=AssertionError):
            self.assertEqual(self.resolve("{task_assignments}").state, ())

    def test_errors_are_not_success_shaped_empty_fields(self):
        with patch.object(
            self.registry, "get_schedule_plan", side_effect=sqlite3.OperationalError("test"),
        ), self.assertRaises(sqlite3.Error):
            self.resolve()
        with self.assertRaisesRegex(ValueError, "не существует"):
            self.resolve(assignment_field("missing"))
        self.plan("sound", {"звук": ["A"]}, {"звук": 6}, sunday=date(2026, 12, 27))
        self.plan("sound", {"сборка": ["B"]}, {"сборка": -1})
        with self.assertRaises(EventNoteResolutionError):
            self.resolve(event=date(2027, 1, 2))

    def preview(self, body, *, manual=False):
        reminder = self.registry.list_group_reminders("sound")[0]
        with patch("bot.app.group_reminder_occurrence", return_value=(
            SUNDAY, date(2026, 12, 31), None,
        )), patch("bot.app.datetime") as clock:
            clock.now.return_value = datetime(2027, 1, 1, 9, tzinfo=TZ)
            return asyncio.run(app.get_group_reminder_preview(
                reminder["id"], self.credentials, self.path, TZ, self.registry, LOG,
                body=body, manual=manual,
            ))

    def test_scheduled_preview_uses_send_date_manual_uses_today(self):
        body = "{task_assignments}\n{week_task_assignments}"
        scheduled = self.preview(body)
        manual = self.preview(body, manual=True)
        self.assertTrue(scheduled["has_data"], scheduled)
        self.assertTrue(manual["has_data"], manual)
        self.assertIn("спевка", scheduled["text"])
        self.assertNotIn("спевка", manual["text"])
        self.assertIn("звук", manual["text"])

    def test_preview_surfaces_missing_source_and_database_errors(self):
        result = self.preview("Text\n" + assignment_field("kitchen"))
        self.assertTrue(result["has_data"])
        self.assertEqual(result["text"], "Text\n")
        self.assertTrue(result["warnings"])
        with patch("bot.app.resolve_assignment_fields", side_effect=sqlite3.OperationalError("test")):
            result = self.preview("{week_task_assignments}")
        self.assertFalse(result["has_data"])
        self.assertIsNotNone(result["error"])

    def test_preview_reports_replacement_conflict_not_template_syntax(self):
        message = "Не удалось определить неделю сохранённой замены."
        with patch("bot.app.resolve_assignment_fields",
                   side_effect=ReplacementResolutionError(message)):
            result = self.preview("{week_task_assignments}")
        self.assertFalse(result["has_data"])
        self.assertEqual(result["error"], message)

    def test_preview_reports_replacement_conflict_in_schedule_snapshot(self):
        message = "Не удалось определить неделю сохранённой замены."
        with patch("bot.app._approved_service_events",
                   side_effect=ReplacementResolutionError(message)):
            result = self.preview("{task_assignments}")
        self.assertFalse(result["has_data"])
        self.assertEqual(result["error"], message)

    def test_preview_and_manual_state_ignore_unrelated_service_conflicts(self):
        self.plan("kitchen", {"старший": ["Other"]})
        original = self.registry.list_replacements

        def replacements(service, day, **kwargs):
            if service == "kitchen":
                raise ReplacementResolutionError("Неоднозначная замена")
            return original(service, day, **kwargs)

        with patch.object(self.registry, "list_replacements", side_effect=replacements):
            result = self.preview("{task_assignments}", manual=True)
            self.assertTrue(result["has_data"], result)
            state = app._group_preview_state(
                self.registry, self.credentials.yandex_public_url, "sound", SUNDAY,
            )
        self.assertEqual(state, result["schedule_state"])
        self.assertTrue(state)
        self.assertTrue(all(event.service_id == "sound" for event in state[0]))

    def test_template_preview_uses_same_fields_and_exposes_warnings(self):
        template = "{week_task_assignments}\n" + assignment_field("kitchen")
        with patch("bot.app._next_sunday_in_tz", return_value=SUNDAY), patch(
            "bot.app.datetime",
        ) as clock:
            clock.now.return_value = datetime(2026, 12, 31, 9, tzinfo=TZ)
            result = asyncio.run(app.get_template_preview(
                "sound", "default", template, self.credentials, self.path,
                TZ, self.registry, LOG,
            ))
        self.assertTrue(result["has_data"], result)
        self.assertEqual(result["text"], self.resolve(template).week + "\n")
        self.assertTrue(result["warnings"])

    def test_scheduled_send_aborts_without_delivery_mark_if_related_source_changes(self):
        from bot.assignment_fields import AssignmentFields

        reminder = self.registry.list_group_reminders("sound")[0]
        template = assignment_field("order")
        self.registry.update_group_reminder(1001, reminder["id"], days=3, body=template)
        bot = SimpleNamespace(send_message=AsyncMock())
        values = self.resolve(template)
        stale = AssignmentFields(state=("changed",))
        with patch("bot.app.datetime") as clock, patch(
            "bot.app.resolve_assignment_fields", side_effect=[values, stale],
        ), patch("bot.app._next_sunday_in_tz", return_value=SUNDAY):
            clock.now.return_value = datetime(2026, 12, 31, 18, tzinfo=TZ)
            asyncio.run(app._process_service_reminder(
                bot, self.credentials, self.path, TZ, self.registry,
                "sound", reminder["id"], LOG, LOG, run_date=date(2026, 12, 31),
            ))
        self.assertFalse(any(
            call.args[0] == -10002 for call in bot.send_message.await_args_list
        ))
        self.assertFalse(self.registry.is_group_reminder_delivered(
            reminder["id"], SUNDAY.isoformat(), "group:-10002",
        ))

    def test_mock_group_delivery_matches_preview_and_never_resends_on_related_change(self):
        reminder = self.registry.list_group_reminders("sound")[0]
        template = "{week_task_assignments}\n" + assignment_field("order", "старший")
        self.registry.set_responsible_contact(
            1001, "sound", "звук", "A", 501, username="sound_user",
        )
        self.registry.set_responsible_contact(
            1001, "order", "старший", "D", 504, username="other_user",
        )
        self.registry.update_group_reminder(
            1001, reminder["id"], days=3, body=template,
        )
        bot = SimpleNamespace(send_message=AsyncMock())
        now = datetime(2026, 12, 31, 18, tzinfo=TZ)

        async def run():
            with patch("bot.app.datetime") as clock, patch(
                "bot.app.send_admin_reports", new=AsyncMock(),
            ), patch("bot.app._next_sunday_in_tz", return_value=SUNDAY):
                clock.now.return_value = now
                preview = await app.get_group_reminder_preview(
                    reminder["id"], self.credentials, self.path, TZ, self.registry, LOG,
                )
                await app._process_service_reminder(
                    bot, self.credentials, self.path, TZ, self.registry,
                    "sound", reminder["id"], LOG, LOG, run_date=now.date(),
                )
                return preview

        preview = asyncio.run(run())
        sends = [call for call in bot.send_message.await_args_list if call.args[0] == -10002]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].args[1], render_screen_chunks(preview["text"])[0])
        self.assertIn('<a href="tg://user?id=501">A</a>', sends[0].args[1])
        self.assertNotIn("@sound_user", sends[0].args[1])
        self.assertIn("⭐ старший — D", sends[0].args[1])
        self.assertNotIn("@other_user", sends[0].args[1])
        self.registry.set_replacement(
            "order", SUNDAY.isoformat(), "старший", "D", "E",
            telegram_id=505, username="", source="admin", created_by=1001,
        )
        asyncio.run(run())
        self.assertEqual(len([
            call for call in bot.send_message.await_args_list if call.args[0] == -10002
        ]), 1)

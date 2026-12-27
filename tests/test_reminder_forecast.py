import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from bot.assignment_fields import assignment_field
from bot.excel_parser import RosterMember
from bot.reminder_forecast import _Snapshot, forecast
from bot.app import _range_reminder_week
from bot.service_registry import ServiceRegistry


TZ = ZoneInfo("Europe/Moscow")
NOW = datetime(2026, 12, 23, 12, tzinfo=TZ)
SUNDAY = "2026-12-27"


class ReminderForecastTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "registry.sqlite"
        self.registry = ServiceRegistry(self.path)
        self.registry.initialize(1001, -99999)
        self.registry.set_group_chat(1001, "sound", -10002, enabled=True)
        with self.registry._connection() as db:
            db.execute("UPDATE group_reminders SET enabled=0")
            db.execute("INSERT INTO max_group_chats VALUES ('sound', -10003, 'Sound')")
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Анна", ("звук",)), RosterMember("Борис", ("звук",)),
        ]})
        self.registry.set_responsible_contact(1001, "sound", "звук", "Борис", 12345678, "private")

    def add(self, days=1, clock="19:30", **kwargs):
        return self.registry.add_group_reminder(1001, "sound", days, clock, **kwargs)

    def plan(self, *, day=SUNDAY, offset=None, window=None, approved=True):
        task = {"name": "звук", "needed": 1, "max": 1}
        if window:
            task.update(window=window, default_day=window[0])
        slots = {day: {"звук": ["Анна"]}}
        self.registry.save_schedule_draft(
            "sound", day[:7], run_id=None, dates=[day], tasks=[task], slots=slots, last_served={},
        )
        if approved:
            self.registry.approve_schedule_plan(
                1001, "sound", day[:7], slots, chat_id=None, message_id=None,
                approved_slot_days={day: {"звук": {"Анна": offset}}} if offset is not None else None,
            )

    def read(self, now=NOW, **query):
        return forecast(self.path, query, TZ, now=now, admin_id=1001, public_url="fixture")

    def test_read_only_snapshot_resolves_approved_one_off_after_telegram_change(self):
        from bot import identity_sync, team_binding
        from bot.identity_rehearsal import prepare_test_catalog

        reg = self.registry
        reg.bind_service_member(1001, "sound", "Анна", 2001, tasks=["звук"])
        self.plan()
        owner = {"sunday": SUNDAY, "date": SUNDAY, "task": "звук", "key": "Анна",
                 "name": "Анна", "telegram_id": 2001}
        with reg._connection() as db:
            db.execute("UPDATE schedule_plans SET approved_one_off_json=?", (json.dumps([owner]),))
        prepare_test_catalog(reg, revision="a" * 40)
        with reg._connection() as db:
            member, = db.execute(
                "SELECT membership_id FROM memberships WHERE service_id='sound' AND local_name='Анна'"
            ).fetchone()
            info = team_binding.binding_info(reg, db, 1001, member)
        args = reg, 1001, member, info["revision"], 2002, "new_user"
        team_binding.confirm_binding(*args, team_binding.preview_binding(*args)["token"])
        day = date.fromisoformat(SUNDAY)
        expected = reg.one_off_contacts("sound", day)
        self.assertEqual(expected["звук", "Анна"]["telegram_id"], 2002)
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            snapshot = _Snapshot(self.path, db)
            self.assertEqual(snapshot.one_off_contacts("sound", day), expected)
            with patch.object(identity_sync, "read_plan", wraps=identity_sync.read_plan) as read_plan:
                plan = snapshot.get_schedule_plan("sound", SUNDAY[:7])
                read_plan.assert_called_once_with(db, plan)
            self.assertEqual(plan["approved_one_off"], [owner])
            self.assertEqual(db.total_changes, 0)

    def test_preview_reads_current_replacements_and_notes_without_writing_or_downloading(self):
        self.plan()
        self.add(body="План {sunday_date}\n{task_assignments}\n{informational_notes}")
        self.registry.save_schedule_notes(
            hashlib.sha256(b"fixture").hexdigest(), "digest", [["sound", SUNDAY, "2я часть", "пауза"]],
        )
        with patch("bot.app._download_schedule") as download, patch("bot.app.get_group_reminder_preview") as render:
            result = self.read()
            render.assert_not_called()
            self.assertNotIn("Анна", json.dumps(result, ensure_ascii=False))
            card, = result["cards"]
            self.assertIsNone(card["warning"])
            self.assertIsNone(card["planned_delete_at"])
            self.assertEqual(card["channels"], ["telegram", "max"])
            download.assert_not_called()
        self.registry.set_replacement(
            "sound", SUNDAY, "звук", "Анна", "Борис", 12345678, "private", "admin", 1001,
        )
        before = self.path.read_bytes()
        with patch("bot.app._download_schedule") as download:
            data = self.read(preview=card["key"])
            download.assert_not_called()
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(set(data), {"text"})
        for value in ("27.12.2026", "Борис", "пауза"):
            self.assertIn(value, data["text"])
        for value in ("Анна", "private", "12345678", "LINK:"):
            self.assertNotIn(value, data["text"])

    def test_unapproved_channel_filters_and_complete_or_partial_delivery(self):
        self.plan(approved=False)
        reminder = self.add()
        self.registry.set_group_reminder_default_ttl(1001, "sound", 24)
        card, = self.read(channel="max")["cards"]
        self.assertEqual(card["channels"], ["max"])
        self.assertEqual(card["event_date"], SUNDAY)
        self.assertEqual(card["planned_at"], "2026-12-26T16:30:00+00:00")
        self.assertEqual(card["planned_delete_at"], "2026-12-27T16:30:00+00:00")
        self.assertEqual(card["warning"], "Нет утверждённого графика")
        self.assertIsNone(self.read(preview=card["key"]))
        self.registry.set_group_reminder_ttl(1001, reminder, 1)
        self.registry.mark_group_reminder_delivered(reminder, SUNDAY, "group:-10002")
        self.assertFalse(self.read(channel="telegram")["cards"])
        remaining, = self.read(service="sound")["cards"]
        self.assertEqual(remaining["channels"], ["max"])
        self.assertEqual(remaining["ttl_hours"], 1)
        self.assertFalse(self.read(service="kitchen")["cards"])
        self.registry.mark_group_reminder_delivered(reminder, SUNDAY, "max:-10003")
        self.assertFalse(self.read()["cards"])

    def test_window_is_half_open_and_stale_previews_are_unavailable(self):
        self.plan()
        self.add(0, "12:00")
        now = datetime(2026, 12, 27, 12, tzinfo=TZ)
        card, = self.read(now)["cards"]
        self.assertEqual(card["event_date"], SUNDAY)
        after = now + timedelta(microseconds=1)
        self.assertIsNone(self.read(after, preview=card["key"]))
        next_card, = self.read(after)["cards"]
        self.assertEqual(next_card["event_date"], "2027-01-03")
        self.registry.set_service_enabled(1001, "sound", False)
        self.assertFalse(self.read(now)["cards"])
        self.assertIsNone(self.read(now, preview=card["key"]))

    def test_approved_one_off_task_date_uses_source_week_for_period(self):
        self.plan(offset=-2)
        reminder = self.add(task="звук")
        sunday = date.fromisoformat(SUNDAY)
        self.registry.set_group_reminder_period(1001, reminder, sunday, sunday, today=NOW.date())
        card, = self.read()["cards"]
        self.assertEqual(card["task"], "звук")
        self.assertEqual(card["event_date"], "2026-12-25")
        self.assertEqual(card["planned_at"], "2026-12-24T16:30:00+00:00")
        self.assertIn("Анна", self.read(preview=card["key"])["text"])
        self.registry.set_group_reminder_period(
            1001, reminder, sunday + timedelta(days=7), None, today=NOW.date(),
        )
        self.assertFalse(self.read()["cards"])

    def test_range_uses_source_sunday_for_delivery_and_start_for_task_time(self):
        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        self.plan(window=[-3, 1])
        reminder = self.add(task="звук")
        card, = self.read()["cards"]
        self.assertEqual(card["planned_at"], "2026-12-23T16:30:00+00:00")
        self.assertEqual(card["event_date"], SUNDAY)
        self.assertIn("Анна", self.read(preview=card["key"])["text"])
        self.registry.mark_group_reminder_delivered(reminder, SUNDAY, "max:-10003")
        self.assertEqual(self.read()["cards"][0]["channels"], ["telegram"])

    def test_january_assignment_in_december_with_only_max_or_no_chat(self):
        self.plan(day="2027-01-03", offset=-4)
        self.add(task="звук")
        with self.registry._connection() as db:
            db.execute("UPDATE services SET group_chat_id=NULL WHERE id='sound'")
        now = datetime(2026, 12, 28, 12, tzinfo=TZ)
        card, = self.read(now)["cards"]
        self.assertEqual(card["channels"], ["max"])
        self.assertEqual(card["event_date"], "2026-12-30")
        self.assertEqual(card["planned_at"], "2026-12-29T16:30:00+00:00")
        self.assertIn("Анна", self.read(now, preview=card["key"])["text"])
        with self.registry._connection() as db:
            db.execute("DELETE FROM max_group_chats WHERE service_id='sound'")
        self.assertFalse(self.read(now)["cards"])
        self.assertIsNone(self.read(now, preview=card["key"]))

    def test_unassigned_task_and_withdrawn_preview_are_not_shown(self):
        self.plan()
        self.add(task="сборка")
        self.assertFalse(self.read()["cards"])
        self.add(clock="20:00")
        card, = self.read()["cards"]
        with patch("bot.app.get_group_reminder_preview", return_value={
            "has_data": False, "text": "Отмена", "assignment_removed": True,
        }):
            self.assertIsNone(self.read(preview=card["key"]))

    def test_repeated_hour_does_not_repeat_an_earlier_occurrence(self):
        self.add(0, "02:30")
        tz = ZoneInfo("Europe/Berlin")
        now = datetime(2026, 10, 25, 2, 15, tzinfo=tz, fold=1)
        data = forecast(self.path, {}, tz, now=now)
        self.assertFalse(data["cards"])

    def test_conflicting_range_does_not_hide_unaffected_reminders(self):
        first = self.add()
        self.add(clock="20:00")

        def occurrence(registry, service_id, reminder, anchor):
            if reminder["id"] == first and anchor.isoformat() == SUNDAY:
                raise ValueError("private")
            return _range_reminder_week(registry, service_id, reminder, anchor)

        with patch("bot.app._range_reminder_week", side_effect=occurrence), \
                self.assertLogs("bot.reminder_forecast", level="WARNING") as logs:
            conflict, card = self.read()["cards"]
        self.assertNotIn("private", str(logs.output))
        self.assertEqual(conflict["warning"], "Проверьте даты задач в графике")
        self.assertEqual(card["planned_at"], "2026-12-26T17:00:00+00:00")

    def test_never_looks_for_a_later_dispatch_outside_the_window(self):
        self.plan()
        self.add()
        visited = []

        def check(registry, service_id, reminder, anchor):
            visited.append(anchor)
            return _range_reminder_week(registry, service_id, reminder, anchor)

        with patch("bot.app._range_reminder_week", side_effect=check):
            card, = self.read()["cards"]
        self.assertEqual(card["event_date"], SUNDAY)
        self.assertEqual(visited, [NOW.date() + timedelta(days=d) for d in range(1, 8)])

    def test_unicode_digits_match_scheduled_time(self):
        self.add(clock="1８:0０")
        self.add(clock="20:00")
        self.assertEqual([c["planned_at"] for c in self.read()["cards"]],
                         ["2026-12-26T15:00:00+00:00", "2026-12-26T17:00:00+00:00"])

    def test_missing_schedule_warnings_survive_long_or_empty_preview(self):
        self.plan()
        field = assignment_field("kitchen")
        self.add(body="📅" * 2100 + field)
        self.add(clock="20:00", body=field)
        long, empty = self.read()["cards"]
        for card, reason in ((long, "Telegram"), (empty, "пропустит")):
            data = self.read(preview=card["key"])
            self.assertIn("нет утверждённого графика", data["warnings"][0])
            self.assertIn(reason, data["warning"])

    def test_preview_returns_corrective_warning_for_a_stale_task_field(self):
        self.plan()
        self.add(body=assignment_field("sound", "сборка"))
        card, = self.read()["cards"]
        data = self.read(preview=card["key"])
        self.assertIn("Выберите поле заново", data["warning"])
        self.assertNotIn("text", data)
        with patch("bot.app.get_group_reminder_preview", return_value={
            "has_data": False, "error": "Нет данных из графика.",
        }):
            self.assertIsNone(self.read(preview=card["key"]))

    def test_preview_explains_empty_text_and_telegram_limit(self):
        self.plan()
        self.add(body="{informational_notes}")
        self.add(clock="20:00", body="📅" * 2100)
        empty, long = self.read()["cards"]
        self.assertIn("пропустит", self.read(preview=empty["key"])["warning"])
        data = self.read(preview=long["key"])
        self.assertIn("Telegram", data["warning"])
        self.assertEqual(data["text"], "📅" * 2100)

    def test_sort_then_page_and_validate_query(self):
        for minute in reversed(range(31)):
            self.add(1, f"10:{minute:02}")
        first = self.read()
        last = self.read(page="1")
        self.assertEqual(first["total"], 31)
        self.assertEqual(len(first["cards"]), first["page_size"])
        self.assertEqual(len(last["cards"]), 1)
        cards = first["cards"] + last["cards"]
        stamps = [card["planned_at"] for card in cards]
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(len({card["key"] for card in cards}), 31)
        for query in ({"state": "sent"}, {"page": "-1"}, {"channel": "all"},
                      {"preview": "../private"}, {"preview": "a" * 32, "page": "1"}):
            with self.subTest(query=query), self.assertRaises(ValueError):
                self.read(**query)

import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot import draft_archive, editor_history, identity_plans, readiness, schedule_editor, schedule_plan, team_binding
from bot.identity_rehearsal import prepare_test_catalog
from bot.schedule_editor import EditorConflict
from bot.service_registry import ServiceRegistry, StaleDraftRefresh
from bot.services import task_day_key
from tests.test_readiness import LOG, TZ, fake_bot

ADMIN, SERVICE, MONTH, DAY = 1001, "sound", "2026-11", "2026-11-01"
ROLE, OTHER = "звук", "сборка"


class DraftArchiveTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.r = ServiceRegistry(Path(temp.name) / "registry.sqlite3")
        self.r.initialize(ADMIN, -10001)
        self.r.set_group_chat(ADMIN, SERVICE, -1005555, enabled=True)
        for i, name in enumerate(("Алексей", "Борис"), 501):
            self.r.bind_service_member(ADMIN, SERVICE, name, i, tasks=[ROLE, OTHER])
        prepare_test_catalog(self.r)
        self.bot = fake_bot()
        self.bot.unpin_chat_message = AsyncMock()
        self.slots = {DAY: {ROLE: ["Алексей"], OTHER: []}}
        self.days = {DAY: {task_day_key("Алексей", ROLE): -1}}
        self.save()

    def save(self, *, actor=None, person="Алексей", run_id=None):
        return self.r.save_schedule_draft(
            SERVICE, MONTH, run_id=run_id, dates=[DAY], tasks=schedule_plan.plan_tasks(self.r, SERVICE),
            slots={DAY: {ROLE: [person], OTHER: []}}, last_served={}, days=self.days if person == "Алексей" else {},
            actor_id=actor,
        )

    def stored(self):
        return self.r.get_schedule_plan(SERVICE, MONTH)

    def history(self):
        with self.r._connection(notify=False) as db:
            return draft_archive.history(db, SERVICE, MONTH)

    def last_event(self):
        with self.r._connection(notify=False) as db:
            return editor_history.history(db, SERVICE, MONTH, 0)["items"][0]

    def preview(self, archive_id=None):
        return draft_archive.prepare(self.r, ADMIN, SERVICE, MONTH, archive_id)

    def commit(self, params):
        draft_archive.commit(self.r, ADMIN, SERVICE, MONTH, **params)

    def archive(self):
        self.commit(self.preview()[1])
        return self.history()[0]["id"]

    def launch(self):
        return asyncio.run(readiness.launch_run(
            self.bot, self.r, self.r.get_service(SERVICE), 2026, 11,
            datetime(2026, 10, 22, 20, tzinfo=TZ), TZ, LOG, 4096, actor_id=ADMIN,
        ))

    def test_manual_archive_restore_and_replace_preserve_ids_and_dates(self):
        first = self.archive()
        self.assertIsNone(self.stored())
        self.assertEqual(self.history()[0]["reason"], "Архивирован вручную")
        self.assertEqual(self.last_event()["title"], "Черновик архивирован вручную")
        self.assertNotEqual(self.history()[0]["actor"], "Система")
        self.save(person="Борис")
        text, params = self.preview(first)
        self.assertIn("Алексей (31.10)", text)
        self.assertIn("Текущий черновик", text)
        self.assertEqual(len(self.history()), 1)
        self.commit(params)
        self.assertEqual(self.stored()["slots"], self.slots)
        self.assertEqual(self.last_event()["title"], "Черновик возвращён из архива")
        self.assertEqual(self.stored()["days"], self.days)
        self.assertTrue(self.stored()["editor_draft"])
        self.assertIsNone(self.stored()["approved"])
        self.assertEqual(self.stored()["editor_owners"][0]["telegram_id"], 501)
        self.assertIn("Борис", self.preview(self.history()[0]["id"])[0])
        self.assertEqual(len(self.history()), 2)
        with self.assertRaises(EditorConflict):
            self.commit(params)

    def test_successful_launch_retains_approval_and_retry_cannot_archive_again(self):
        approved = self.r.approve_schedule_plan(ADMIN, SERVICE, MONTH, self.slots, chat_id=-1005555,
                                                message_id=77, days=self.days)
        self.r.set_schedule_slots(ADMIN, SERVICE, MONTH, {DAY: {ROLE: ["Борис"], OTHER: []}})
        run = self.launch()
        self.bot.unpin_chat_message.assert_not_awaited()
        self.assertFalse(self.stored()["draft_changed"])
        for field in ("approved", "approved_days", "approved_at", "message_ids", "baseline"):
            self.assertEqual(self.stored()[field], approved[field])
        entry, = self.history()
        self.assertEqual(entry["reason"], "Архивирован из-за запуска опроса")
        self.assertNotEqual(entry["actor"], "Система")
        self.commit(self.preview(entry["id"])[1])
        self.assertEqual(self.stored()["slots"][DAY][ROLE], ["Борис"])
        self.assertEqual(self.stored()["approved"], self.slots)
        self.assertEqual(self.stored()["run_id"], run["id"])
        self.r.attach_readiness_poll(run["id"], poll_id=run["poll_id"], chat_id=run["chat_id"],
                                     message_id=run["message_id"], intro_message_id=None)
        self.assertEqual(self.history(), [entry])
        self.assertEqual(self.stored()["slots"][DAY][ROLE], ["Борис"])
        self.assertEqual(self.r.get_readiness_run(SERVICE, MONTH)["status"], "open")

    def test_auto_preview_preserves_draft_and_successful_start_archives_as_system(self):
        self.r.set_readiness_settings(ADMIN, SERVICE, enabled=True)
        for day in (18, 19):
            asyncio.run(readiness.run_readiness_tick(
                self.bot, self.r, datetime(2026, 10, day, 10, 0, tzinfo=TZ), TZ, ADMIN, LOG, 4096,
            ))
            if day == 18:
                self.assertEqual(self.history(), [])
                self.assertEqual(self.stored()["slots"], self.slots)
        self.bot.send_poll.assert_awaited_once()
        self.assertIsNone(self.stored())
        self.assertEqual(self.history()[0]["actor"], "Система")
        self.assertEqual(self.last_event()["author"], "Система")
        self.assertEqual(self.last_event()["title"], "Черновик архивирован из-за запуска опроса")

    def test_delivery_failure_keeps_draft(self):
        self.bot.send_poll.side_effect = ValueError("delivery")
        with self.assertRaisesRegex(ValueError, "delivery"):
            self.launch()
        self.assertEqual(self.history(), [])
        self.assertEqual(self.stored()["slots"], self.slots)

    def test_open_after_poll_timeout_archives_previous_draft_once_and_can_restore_it(self):
        self.bot.send_poll.side_effect = asyncio.TimeoutError()
        with self.assertRaisesRegex(ValueError, "проверьте"):
            self.launch()
        run = self.r.get_readiness_run(SERVICE, MONTH)
        self.assertEqual((run["status"], run["poll_id"]), ("closed", None))
        self.assertEqual(self.history(), [])
        self.assertEqual(self.stored()["slots"], self.slots)

        # Opening the closed poll in Telegram calculates its first draft.
        generated = asyncio.run(schedule_plan.ensure_plan(self.r, run, None, LOG))
        self.assertEqual(generated["run_id"], run["id"])
        entry, = self.history()
        self.assertEqual(entry["actor"], "Система")
        self.assertEqual(entry["reason"], "Архивирован при пересчёте")
        asyncio.run(schedule_plan.ensure_plan(self.r, run, None, LOG))
        self.save(person="Борис", run_id=run["id"])
        self.assertEqual(self.history(), [entry])
        self.commit(self.preview(entry["id"])[1])
        restored = self.stored()
        self.assertEqual(restored["slots"], self.slots)
        self.assertEqual(restored["days"], self.days)
        self.assertTrue(schedule_editor.plan_current(run, restored))

    def test_attachment_rollback_even_if_stop_fails(self):
        self.bot.stop_poll.side_effect = ValueError("stop")
        with patch("bot.draft_archive.retire", side_effect=ValueError("retire")):
            with self.assertRaisesRegex(ValueError, "retire"):
                self.launch()
        self.assertEqual(self.history(), [])
        self.assertEqual(self.stored()["slots"], self.slots)
        run = self.r.get_readiness_run(SERVICE, MONTH)
        self.assertEqual(run["status"], "closed")
        with patch("bot.draft_archive.capture", side_effect=sqlite3.OperationalError("disk")):
            with self.assertRaises(sqlite3.OperationalError):
                asyncio.run(schedule_plan.ensure_plan(self.r, run, None, LOG))
        self.assertEqual(self.stored()["slots"], self.slots)
        self.assertIsNone(self.stored()["run_id"])

    def test_changed_draft_during_delivery_is_preserved(self):
        def changed(*args, **kwargs):
            self.save(person="Борис")
            return self.bot.send_poll.return_value
        self.bot.send_poll.side_effect = changed
        with self.assertRaises(StaleDraftRefresh):
            self.launch()
        self.assertEqual(self.history(), [])
        self.assertEqual(self.stored()["slots"][DAY][ROLE], ["Борис"])

    def test_unstoppable_poll_archives_changed_draft_with_author_and_can_restore_it(self):
        def changed(*args, **kwargs):
            self.save(person="Борис")
            return self.bot.send_poll.return_value

        self.bot.send_poll.side_effect = changed
        self.bot.stop_poll.side_effect = RuntimeError("network")
        with self.assertRaises(StaleDraftRefresh):
            self.launch()
        run = self.r.get_readiness_run(SERVICE, MONTH)
        self.assertEqual((run["status"], run["poll_id"]), ("closed", "poll-1"))
        self.assertFalse(run["poll_stopped"])
        self.assertTrue(run["closed_announced"] and run["result_sent"])
        self.assertIsNone(self.stored())
        entry, = self.history()
        self.assertNotEqual(entry["actor"], "Система")
        with self.r._connection(notify=False) as db:
            row = db.execute("SELECT actor_id,launch_id,reason FROM schedule_draft_archives").fetchone()
            self.assertEqual(tuple(row), (ADMIN, run["id"], "poll"))
        self.commit(self.preview(entry["id"])[1])
        self.assertEqual(self.stored()["run_id"], run["id"])
        self.assertEqual(self.stored()["slots"][DAY][ROLE], ["Борис"])
        self.assertTrue(schedule_editor.plan_current(run, self.stored()))

    def approve_previous_service(self):
        slots = {"2026-10-18": {ROLE: ["Борис"], OTHER: []}}
        self.r.save_schedule_draft(
            SERVICE, "2026-10", run_id=None, dates=list(slots), tasks=self.stored()["tasks"],
            slots=slots, last_served={},
        )
        self.r.approve_schedule_plan(ADMIN, SERVICE, "2026-10", slots, chat_id=None, message_id=None)

    def test_namesake_before_calculation_does_not_inherit_approved_history_on_restore(self):
        self.approve_previous_service()
        self.r.remove_service_member(ADMIN, SERVICE, "Борис")
        self.r.bind_service_member(ADMIN, SERVICE, "Борис", 599, tasks=[ROLE])
        self.r.save_schedule_draft(
            SERVICE, MONTH, run_id=None, dates=[DAY], tasks=self.stored()["tasks"], slots=self.slots,
            last_served={"Борис": "2026-10-18"},
        )
        self.commit(self.preview(self.archive())[1])
        self.assertEqual(self.stored()["last_served"], {})

    def test_restore_keeps_calculated_history_for_person_never_given_a_slot(self):
        self.approve_previous_service()
        self.r.save_schedule_draft(
            SERVICE, MONTH, run_id=None, dates=[DAY], tasks=self.stored()["tasks"], slots=self.slots,
            last_served={"Борис": "2026-10-18"},
        )
        self.commit(self.preview(self.archive())[1])
        shown = schedule_plan.draft_display(self.stored(), self.r.readiness_people(SERVICE))
        self.assertEqual(shown["last_served"], {"Борис": "2026-10-18"})
        self.r.remove_service_member(ADMIN, SERVICE, "Борис")
        self.r.bind_service_member(ADMIN, SERVICE, "Борис", 599, tasks=[ROLE])
        self.commit(self.preview(self.archive())[1])
        self.assertEqual(self.stored()["last_served"], {})

    def test_summary_maps_verified_calendar_by_unlinked_membership_only(self):
        from bot.excel_parser import RosterMember
        self.r.sync_service_rosters({SERVICE: [RosterMember("Олег", (ROLE,))]})
        people = self.r.readiness_people(SERVICE, include_membership_ids=True)
        person = next(p for p in people if p["name"] == "Олег")
        mid = person["membership_id"]
        today, before = date.fromisoformat(DAY), date(2026, 10, 25)
        calendar = {mid: {today}, -1: {before}}, {mid: before}
        with patch.object(schedule_plan, "membership_calendar", return_value=calendar):
            _, days, previous = schedule_plan.member_month_assignments(self.r, SERVICE, today, people)
            self.assertEqual((days, previous), ({"Олег": {today}}, {"Олег": before}))
            self.r.sync_service_rosters({SERVICE: []})
            _, days, previous = schedule_plan.member_month_assignments(
                self.r, SERVICE, today, self.r.readiness_people(SERVICE, include_membership_ids=True),
            )
            self.assertEqual((days, previous), ({}, {}))

    def archive_with_parked_history(self):
        self.r.save_schedule_draft(
            SERVICE, MONTH, run_id=None, dates=[DAY], tasks=self.stored()["tasks"], slots=self.slots,
            last_served={"Алексей": "2026-10-18"},
        )
        args = self.r, ADMIN, SERVICE, MONTH
        loaded = schedule_editor.execute(*args, {"action": "load"})
        saved = schedule_editor.execute(*args, {"action": "save", "version": loaded["version"]})
        schedule_editor.execute(*args, {
            "action": "save", "version": saved["version"],
            "operations": [{"op": "replace", "day": DAY, "task": ROLE, "person": "Алексей", "new_person": "Борис"}],
        })
        parked = self.stored()["last_served"]
        self.assertNotIn("Алексей", parked)
        self.assertEqual(list(parked.values()), ["2026-10-18"])
        return self.archive(), parked

    def test_restore_keeps_account_history_without_slots_across_verified_rebind(self):
        archive, parked = self.archive_with_parked_history()
        self.commit(self.preview(archive)[1])
        self.assertEqual(self.stored()["last_served"], parked)
        archive = self.archive()
        with self.r._connection() as db:
            db.execute("BEGIN")
            mid, = db.execute("SELECT membership_id FROM service_members WHERE telegram_id=501").fetchone()
            info = team_binding.binding_info(self.r, db, ADMIN, mid)
        args = self.r, ADMIN, mid, info["revision"], 599, "new_user"
        team_binding.confirm_binding(*args, team_binding.preview_binding(*args)["token"])
        self.commit(self.preview(archive)[1])
        self.assertEqual(self.stored()["last_served"], parked)
        shown = schedule_plan.draft_display(self.stored(), self.r.readiness_people(SERVICE))
        self.assertEqual(shown["last_served"], {"Алексей": "2026-10-18"})
        self.assertEqual(shown["slots"][DAY][ROLE], ["Борис"])

    def test_restore_does_not_transfer_parked_history_to_a_namesake(self):
        archive, _ = self.archive_with_parked_history()
        self.r.remove_service_member(ADMIN, SERVICE, "Алексей")
        self.r.bind_service_member(ADMIN, SERVICE, "Алексей", 599, tasks=[ROLE, OTHER])
        self.commit(self.preview(archive)[1])
        self.assertEqual(self.stored()["last_served"], {})

    def test_missing_member_and_namesake_do_not_inherit_the_slot(self):
        archive = self.archive()
        _, params = self.preview(archive)
        self.r.remove_service_member(ADMIN, SERVICE, "Алексей")
        self.r.bind_service_member(ADMIN, SERVICE, "Алексей", 599, tasks=[ROLE, OTHER])
        with self.assertRaises(EditorConflict):
            self.commit(params)
        text, fresh = self.preview(archive)
        self.assertIn("останутся свободными", text)
        self.assertNotIn("Алексей", text)
        self.commit(fresh)
        self.assertEqual(self.stored()["slots"][DAY][ROLE], [])
        self.assertEqual(self.stored()["days"], {})

    def test_disabled_task_and_wrong_scope_are_rejected(self):
        archive = self.archive()
        with self.assertRaises(PermissionError):
            draft_archive.prepare(self.r, 9899, SERVICE, MONTH, archive)
        with self.assertRaises(ValueError):
            draft_archive.prepare(self.r, ADMIN, SERVICE, "2026-12", archive)
        self.r.set_service_task_enabled(ADMIN, SERVICE, ROLE, False)
        with self.assertRaisesRegex(ValueError, "отключена"):
            self.preview(archive)
        self.assertIsNone(self.stored())

    def test_only_changed_manual_recalculation_archives(self):
        self.save(actor=ADMIN)
        self.save(person="Борис")
        self.assertEqual(self.history(), [])
        self.save(actor=ADMIN)
        self.assertEqual(self.history()[0]["reason"], "Архивирован при пересчёте")

    def test_excel_import_archives_working_copy_and_restore_keeps_excel_approval(self):
        imported = {DAY: {ROLE: ["Борис"], OTHER: []}}
        self.r.import_excel_plan(ADMIN, SERVICE, MONTH, dates=[DAY], tasks=self.stored()["tasks"],
                                 slots=imported, days={})
        entry, = self.history()
        self.assertIn("Excel", entry["reason"])
        self.assertFalse(self.stored()["draft_changed"])
        self.commit(self.preview(entry["id"])[1])
        self.assertEqual(self.stored()["approved"], imported)
        self.assertEqual(self.stored()["slots"], self.slots)
        self.archive()
        self.assertFalse(self.stored()["draft_changed"])
        self.assertEqual(self.stored()["approved"], imported)

    def test_unverified_legacy_assignment_is_never_claimed_by_a_new_member(self):
        self.save(person="Иван")
        archive = self.archive()
        self.r.bind_service_member(ADMIN, SERVICE, "Иван", 508, tasks=[ROLE])
        text, params = self.preview(archive)
        self.assertIn("останутся свободными", text)
        self.assertNotIn("Иван", text)
        self.commit(params)
        self.assertEqual(self.stored()["slots"][DAY][ROLE], [])

    def test_restore_does_not_grant_an_old_task_after_eligibility_is_removed(self):
        archive = self.archive()
        self.r.set_service_member_tasks(ADMIN, SERVICE, "Алексей", [OTHER])
        text, params = self.preview(archive)
        self.assertIn("останутся свободными", text)
        self.commit(params)
        self.assertEqual(self.stored()["slots"][DAY][ROLE], [])

    def test_archive_survives_startup_and_identity_rehearsal(self):
        archive = self.archive()
        self.r.initialize(ADMIN, -10001)
        prepare_test_catalog(self.r)
        self.commit(self.preview(archive)[1])
        with self.r._connection(notify=False) as db, closing(sqlite3.connect(":memory:")) as copy:
            self.assertEqual(identity_plans.discrepancies(db), [])
            db.backup(copy)
            self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(copy.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(draft_archive.history(copy, SERVICE, MONTH)[0]["id"], archive)

"""An approved Telegram account change must survive pending sends and retries."""
import asyncio
import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bot import app, draft_ownership, readiness, replacement, schedule_plan, team_binding, team_changes
from bot.excel_parser import ServiceAssignment, ServiceEvent
from bot.identity_rehearsal import prepare_test_catalog
from bot.month_summary import send_due_month_summaries
from bot.personal_delivery import personal_accounts, poll_reminder_recipient
from bot.service_registry import ServiceRegistry


class PersonalDeliveryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.registry = ServiceRegistry(self.root / "r.sqlite3")
        self.registry.initialize(1001, -10001)
        self.registry.set_group_chat(1001, "sound", -10055, enabled=True)
        self.registry.bind_service_member(1001, "sound", "Анна", 2001, tasks=["звук"])
        self.registry.set_user_notifications_enabled(2001, "sound", True)
        text_id = self.registry.ensure_user_text(2001, "sound", "звук")
        self.rule = self.registry.add_schedule(text_id, 1, "18:00")["id"]
        self.day = date(2027, 1, 3)
        self.now = datetime(2027, 1, 2, 18, 30, tzinfo=timezone.utc)
        self.bot = SimpleNamespace(send_message=AsyncMock())
        self.logger = MagicMock()
        prepare_test_catalog(self.registry, revision="a" * 40)

    def switch(self, account=2002, *, name="Анна"):
        with self.registry._connection() as db:
            db.execute("BEGIN")
            member = db.execute(
                "SELECT membership_id FROM memberships WHERE service_id='sound' AND local_name=?", (name,),
            ).fetchone()[0]
            info = team_binding.binding_info(self.registry, db, 1001, member)
        args = (self.registry, 1001, member, info["revision"], account, "new_user")
        team_binding.confirm_binding(*args, team_binding.preview_binding(*args)["token"])

    def approve(self, name="Анна"):
        slots = {self.day.isoformat(): {"звук": [name]}}
        self.registry.save_schedule_draft(
            "sound", "2027-01", run_id=None, dates=list(slots),
            tasks=[{"name": "звук", "needed": 1}], slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(1001, "sound", "2027-01", slots, chat_id=None, message_id=None)

    def section(self):
        with self.registry._connection() as db:
            db.execute("BEGIN")
            member, = db.execute(
                "SELECT membership_id FROM memberships WHERE service_id='sound' AND local_name='Анна'"
            ).fetchone()
            return team_changes.editable_card(self.registry, db, 1001, "sound", member, "2027-01")["memberships"][0]

    def test_confirmed_return_preserves_draft_owner_without_reopening_delivery(self):
        from bot.personal_delivery import draft_owner_accounts

        reg, day = self.registry, self.day.isoformat()
        self.approve()
        owner = {"sunday": day, "date": day, "task": "звук", "key": "Анна", "name": "Анна", "telegram_id": 2001}
        with reg._connection() as db:
            db.execute("UPDATE schedule_plans SET approved_one_off_json=?", (json.dumps([owner]),))
        self.switch()
        reg.remove_service_member(1001, "sound", "Анна")
        reg.bind_service_member(1001, "sound", "Анна", 2002, tasks=["звук"], from_assignment=True)
        with reg._connection() as db:
            db.execute("UPDATE schedule_plans SET slots_json=approved_json")
            self.assertEqual(draft_owner_accounts(db, 2002), (2002, 2001))
        self.assertEqual(personal_accounts(reg, 2002), (2002,))
        self.assertEqual(personal_accounts(reg, 2001), ())
        section = self.section()
        self.assertTrue(section["can_exclude"])
        self.assertEqual(section["draft_sundays"], [day])
        member = section["membership_id"]
        change = {"membership_id": member, "revision": section["revision"], "fields": {"issue_ids": []}}
        team_changes.save_card(reg, 1001, "sound", member, "2027-01", [change])
        plan = reg.get_schedule_plan("sound", "2027-01")
        self.assertEqual(plan["slots"][day]["звук"], [])
        self.assertEqual(plan["approved"][day]["звук"], ["Анна"])
        with reg._connection() as db:
            db.execute("DELETE FROM configuration_audit WHERE action='team_telegram_returned'")
            self.assertEqual(draft_owner_accounts(db, 2002), (2002,))

    def test_unresolved_account_blocks_only_affected_draft_slots(self):
        with patch.object(draft_ownership, "draft_owner_accounts", return_value=()) as resolve:
            section = self.section()
            self.assertTrue(section["can_exclude"])
            member = section["membership_id"]
            change = {"membership_id": member, "revision": section["revision"], "fields": {"issue_ids": []}}
            team_changes.save_card(self.registry, 1001, "sound", member, "2027-01", [change])
            resolve.assert_not_called()
            self.approve()
            section = self.section()
            self.assertFalse(section["can_exclude"])
            self.assertIsNone(section["draft_sundays"])
            self.assertTrue(section["unverified_draft_owner"])
            with self.registry._connection() as db:
                self.assertEqual(team_changes._check_draft_owners(db, "sound", "Анна", ["звук"]), [])
                with self.assertRaisesRegex(team_changes.StaleCard, "привязку"):
                    team_changes._check_draft_owners(db, "sound", "Анна")

    def _replace_with_anna(self, account, **kwargs):
        reg, day = self.registry, self.day.isoformat()
        reg.bind_service_member(1001, "sound", "Борис", 3001, tasks=["звук"])
        self.approve("Борис")
        self.assertTrue(reg.set_replacement(
            "sound", day, "звук", "Борис", "Анна", account, "", "admin", 1001, **kwargs,
        ))

    def _check_guest_namesake(self, account):
        reg, day = self.registry, self.day.isoformat()
        self._replace_with_anna(account)
        self.assertEqual(reg.one_off_contacts("sound", self.day)["звук", "Анна"], {})
        self.assertIsNone(reg.contact_name_among("sound", "звук", ["Анна"], 2001, event_date=day))
        self.remind()
        self.logger.exception.assert_not_called()
        self.bot.send_message.assert_not_awaited()
        self.assertFalse(reg.is_user_reminder_delivered(self.rule, day))
        with self.assertRaises(PermissionError):
            reg.set_confirmation("sound", day, "звук", 2001, "confirmed")
        self.assertIsNone(reg.get_confirmation("sound", day, "звук", 2001))

    def test_guest_with_different_account_does_not_notify_or_authorize_namesake(self):
        self._check_guest_namesake(9909)
        # Reapproval retires the guest even though the saved row is retained.
        self.approve()
        self.remind()
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.args[0], 2001)

    def test_guest_without_account_does_not_notify_or_authorize_namesake(self):
        self._check_guest_namesake(None)

    def test_intermediate_account_cannot_claim_chain_ending_in_guest_with_same_name(self):
        reg, day = self.registry, self.day.isoformat()
        self._replace_with_anna(2001)
        for old, new, account in (("Анна", "Вера", 9123), ("Вера", "Анна", 9909)):
            self.assertTrue(reg.set_replacement(
                "sound", day, "звук", old, new, account, "", "admin", 1001,
            ))
        self.assertEqual(reg.one_off_contacts("sound", self.day)["звук", "Анна"], {})
        with self.assertRaises(PermissionError):
            reg.set_confirmation("sound", day, "звук", 2001, "confirmed")
        self.remind()
        self.bot.send_message.assert_not_awaited()

    def test_substitute_delivery_and_confirmation_follow_verified_account_change(self):
        reg, day = self.registry, self.day.isoformat()
        self._replace_with_anna(2001)
        self.switch()
        self.remind()
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.args[0], 2002)
        self.assertTrue(reg.set_confirmation("sound", day, "звук", 2002, "confirmed")[1])
        with self.assertRaises(PermissionError):
            reg.set_confirmation("sound", day, "звук", 2001, "confirmed")

    def test_substitute_alias_accepts_only_the_verified_new_account(self):
        from bot.personal_delivery import substitute_name_among

        reg, day = self.registry, self.day.isoformat()
        reg.bind_service_member(1001, "sound", "Борис", 3001, tasks=["звук"])
        self.approve("Борис")
        reg.set_replacement("sound", day, "звук", "Борис", "Аня", 2001, "", "admin", 1001)
        self.switch()
        args = reg, "sound", day, "звук", ["Аня"]
        self.assertIsNone(substitute_name_among(*args, 2001))
        self.assertEqual(substitute_name_among(*args, 2002), "Аня")
        self.assertTrue(reg.set_confirmation("sound", day, "звук", 2002, "confirmed", name="Аня")[1])

    def test_overwritten_replacement_uses_new_identity_during_automatic_confirmation(self):
        reg, day = self.registry, self.day.isoformat()
        reg.bind_service_member(1001, "sound", "Борис", 3001, tasks=["звук"])
        self.approve("Борис")
        self.assertTrue(reg.set_replacement(
            "sound", day, "звук", "Борис", "Гость", 9909, "", "admin", 1001,
        ))
        self.assertTrue(reg.set_replacement(
            "sound", day, "звук", "Борис", "Анна", 2001, "", "admin", 1001, confirm_substitute=True,
        ))
        self.assertEqual(reg.get_confirmation("sound", day, "звук", 2001), "confirmed")

    def test_substitute_stays_in_team_and_next_replacement_checks_current_account(self):
        from bot.replacement_options import build_options

        reg, day = self.registry, self.day.isoformat()
        reg.bind_service_member(1001, "sound", "Борис", 3001, tasks=["звук"])
        self.approve("Борис")
        # Telegram's display name for this volunteer differs from the roster.
        reg.set_replacement("sound", day, "звук", "Борис", "Аня", 2001, "", "admin", 1001)
        self.assertEqual(self.section()["dates"], [day])
        self.switch()
        self.switch(2003)
        self.assertEqual(self.section()["dates"], [day])
        self.assertEqual(reg.list_replacements("sound", day)[0]["telegram_id"], 2001)
        plan = reg.get_schedule_plan("sound", "2027-01")
        option, = schedule_plan.draft_replacement_options(reg, plan)
        self.assertEqual(option["proposed"], ["Анна"])
        self.assertFalse(option["error"])
        events = [ServiceEvent("sound", self.day, (ServiceAssignment("звук", "Аня"),))]
        preview, = build_options(reg, "sound", self.day, "звук", "Аня",
                                 {"name": "Борис", "telegram_id": 3001}, events)
        self.assertIsNone(preview["error"])
        change, = preview["changes"]
        self.assertEqual((change["old_key"], change["old_telegram_id"]), ("Анна", 2003))
        args = "sound", day, "звук", "Аня"
        self.assertEqual(reg.replacement_old_keys(*args, expected_id=2003), ["Анна"])
        self.assertEqual(reg.replacement_old_keys(*args, expected_id=2001), [])
        with reg._connection() as db:
            db.execute("DELETE FROM configuration_audit WHERE action='team_telegram_bound'")
        self.assertEqual(self.section()["dates"], [])

    def test_exclusion_removes_the_verified_former_account_from_drafts_only(self):
        day = self.day.isoformat()
        self.approve()
        self.switch()
        old_key = "Анна · 2001"
        with self.registry._connection() as db:
            owner = {"sunday": day, "task": "звук", "key": old_key, "name": "Анна", "telegram_id": 2001}
            db.execute(
                "UPDATE schedule_plans SET slots_json=?,days_json=?,editor_owners_json=?",
                (json.dumps({day: {"звук": [old_key]}}), json.dumps({day: {old_key: -1}}), json.dumps([owner])),
            )
        section = self.section()
        self.assertTrue(section["can_exclude"])
        self.assertEqual(section["draft_sundays"], [day])
        member = section["membership_id"]
        change = {"membership_id": member, "revision": section["revision"], "fields": {"exclude": True}}
        team_changes.save_card(self.registry, 1001, "sound", member, "2027-01", [change])
        plan = self.registry.get_schedule_plan("sound", "2027-01")
        self.assertEqual(plan["slots"][day]["звук"], [])
        self.assertEqual(plan["days"], {})
        self.assertEqual(plan["approved"][day]["звук"], ["Анна"])

    def test_task_removal_preserves_another_accounts_draft_key_and_day(self):
        day, other = self.day.isoformat(), "Анна · 3001"
        self.approve()
        with self.registry._connection() as db:
            db.execute(
                "UPDATE schedule_plans SET slots_json=?,days_json=?",
                (json.dumps({day: {"звук": ["Анна · 2001", other]}}),
                 json.dumps({day: {"Анна · 2001": -1, other: -2}})),
            )
        self.registry.set_service_member_tasks(1001, "sound", "Анна", [])
        plan = self.registry.get_schedule_plan("sound", "2027-01")
        self.assertEqual(plan["slots"][day]["звук"], [other])
        self.assertEqual(plan["days"], {day: {other: -2}})

    def test_draft_removal_accepts_verified_former_owner_but_rejects_namesake(self):
        reg, day = self.registry, self.day.isoformat()
        reg.bind_service_member(1001, "sound", "Борис", 3001, tasks=["звук"])
        self.switch(3002, name="Борис")
        self.approve()
        owner = {"sunday": day, "date": day, "task": "звук", "key": "Анна", "name": "Анна", "telegram_id": 2001}
        with reg._connection() as db:
            db.execute("UPDATE schedule_plans SET approved_one_off_json=?", (json.dumps([owner]),))
        self.switch()
        self.assertTrue(self.section()["can_exclude"])
        for account, allowed in ((3001, False), (2001, True)):
            key = "Анна · 2001"
            with reg._connection() as db:
                db.execute("UPDATE schedule_plans SET editor_owners_json=?,slots_json=?",
                           (json.dumps([dict(owner, telegram_id=account, key=key)]),
                            json.dumps({day: {"звук": [key]}})))
            section = self.section()
            self.assertEqual(section["can_exclude"], allowed)
            member = section["membership_id"]
            change = {"membership_id": member, "revision": section["revision"], "fields": {"issue_ids": []}}
            args = reg, 1001, "sound", member, "2027-01", [change]
            if not allowed:
                with self.assertRaises(team_changes.StaleCard):
                    team_changes.save_card(*args)
                continue
            self.assertEqual(section["draft_sundays"], [day])
            team_changes.save_card(*args)
        plan = reg.get_schedule_plan("sound", "2027-01")
        self.assertEqual(plan["slots"][day]["звук"], [])
        self.assertEqual(plan["approved"][day]["звук"], ["Анна"])
        self.assertEqual(plan["approved_one_off"], [owner])

    def remind(self):
        asyncio.run(app._process_user_reminder_schedule(
            self.bot, SimpleNamespace(admin_tg_id=1001, yandex_public_url="unused"), self.root,
            timezone.utc, self.registry, self.rule, self.logger, self.logger, run_date=self.now.date(),
        ))

    def test_change_during_load_rechecks_rule_and_keeps_delivery(self):
        self.approve()

        async def load(*args, **kwargs):
            self.switch()
            return {"звук": ["Анна"]}, True

        with patch.object(app, "_load_service_task_assignments", side_effect=load):
            self.remind()
        self.assertEqual(self.bot.send_message.await_args.args[0], 2002)
        self.switch(2003)
        self.remind()
        self.bot.send_message.assert_awaited_once()
        self.assertTrue(self.registry.is_user_reminder_delivered(self.rule, self.day.isoformat()))

    def test_previous_answer_still_suppresses_reminder(self):
        self.approve()
        self.registry.set_confirmation("sound", self.day.isoformat(), "звук", 2001, "confirmed")
        self.switch()
        self.remind()
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(self.registry.get_confirmation("sound", self.day.isoformat(), "звук", 2001), "confirmed")

    def test_unlinked_legacy_slot_does_not_transfer_to_a_namesake(self):
        self.registry = ServiceRegistry(self.root / "unbound.sqlite3")
        self.registry.initialize(1001, -10001)
        self.registry.set_group_chat(1001, "sound", -10055, enabled=True)
        self.registry.set_service_member_tasks(1001, "sound", "Анна", ["звук"])
        self.approve()
        prepare_test_catalog(self.registry)
        self.check_namesake_delivery()

    def test_pre_migration_approval_does_not_transfer_to_a_namesake(self):
        self.registry = ServiceRegistry(self.root / "legacy.sqlite3")
        self.registry.initialize(1001, -10001)
        self.registry.set_group_chat(1001, "sound", -10055, enabled=True)
        self.registry.bind_service_member(1001, "sound", "Анна", 2001, tasks=["звук"])
        self.approve()
        prepare_test_catalog(self.registry)
        self.assertEqual(self.registry.contact_name_among(
            "sound", "звук", ["Анна"], 2001, event_date=self.day.isoformat()), "Анна")
        self.check_namesake_delivery()

    def test_new_contact_cannot_inherit_a_former_namesakes_approved_slot(self):
        self.approve()
        self.check_namesake_delivery()

    def check_namesake_delivery(self):
        from bot.personal_reminders import personal_reminder_forecast

        reg, day = self.registry, self.day.isoformat()
        reg.remove_service_member(1001, "sound", "Анна")
        reg.set_responsible_contact(1001, "sound", "звук", "Анна", 3001)
        reg.set_user_notifications_enabled(3001, "sound", True)
        text = reg.ensure_user_text(3001, "sound", "звук")
        self.rule = reg.add_schedule(text, 1, "18:00")["id"]
        prepare_test_catalog(reg)
        self.assertEqual(reg.one_off_contacts("sound", self.day)["звук", "Анна"], {})
        self.assertIsNone(reg.contact_name_among("sound", "звук", ["Анна"], 3001, event_date=day))
        forecast = personal_reminder_forecast(reg, 1001, "sound", self.day, self.now.replace(hour=10))
        self.assertNotIn("запланировано", "\n".join(forecast))
        self.remind()
        self.logger.exception.assert_not_called()
        self.bot.send_message.assert_not_awaited()
        self.assertFalse(reg.is_user_reminder_delivered(self.rule, day))
        with self.assertRaises(PermissionError):
            reg.set_confirmation("sound", day, "звук", 3001, "confirmed")
        self.assertIsNone(reg.get_confirmation("sound", day, "звук", 3001))
        # A new approval explicitly assigning the current owner releases the block.
        self.approve()
        self.remind()
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.args[0], 3001)
        self.assertTrue(reg.set_confirmation("sound", day, "звук", 3001, "confirmed")[1])

    def test_queued_job_and_forecast_cannot_use_retired_rule_for_new_issue(self):
        reg, day, task = self.registry, self.day.isoformat(), "Повтор"
        reg.add_service_task(1001, "sound", task)
        reg.set_responsible_contact(1001, "sound", task, "Анна", 2001)
        reg.set_service_member_short_name(1001, "sound", "Анна", "Аня")
        text = reg.ensure_user_text(2001, "sound", task)
        rule = reg.add_schedule(text, 1, "18:00")["id"]
        row = reg.get_user_reminder_schedule(rule)
        self.assertIn(row, reg.list_service_user_reminder_schedules(1001, "sound"))
        self.assertEqual(row["short_name"], "Аня")
        with reg._connection() as db:
            issue = db.execute(
                "SELECT issue_id FROM service_tasks WHERE service_id='sound' AND name=?", (task,),
            ).fetchone()[0]
            self.assertEqual(row["issue_id"], issue)
            db.execute("DELETE FROM service_tasks WHERE service_id='sound' AND name=?", (task,))
        reg.create_replacement_poll(
            "excel", "sound", day, task, "Анна", None, -55, 1, None, "2027-01-02T18:00",
        )
        self.assertIsNone(reg.get_user_reminder_schedule(rule))
        self.assertNotIn(rule, {r["schedule_id"] for r in reg.list_service_user_reminder_schedules(1001, "sound")})
        self.assertIsNotNone(reg.get_user_reminder_schedule(self.rule))

    def test_excel_task_cannot_inherit_same_accounts_confirmation_for_retired_issue(self):
        reg, day, task = self.registry, self.day.isoformat(), "Повтор"
        reg.add_service_task(1001, "sound", task)
        with reg._connection() as db:
            reg._save_confirmation(db, "sound", day, task, 2001, "Анна", "confirmed")
        self.assertEqual(reg.get_confirmation("sound", day, task, 2001), "confirmed")
        with reg._connection() as db:
            db.execute("DELETE FROM service_tasks WHERE service_id='sound' AND name=?", (task,))
        reg.create_replacement_poll(
            "excel", "sound", day, task, "Анна", None, -55, 1, None, "2027-01-02T18:00",
        )
        reg.set_responsible_contact(1001, "sound", task, "Анна", 2001)
        self.assertIsNone(reg.get_confirmation("sound", day, task, 2001))
        self.assertNotIn((task, 2001), reg.list_confirmations("sound", day))
        _, answers, _ = reg.get_personal_reminder_forecast_state(1001, "sound", self.day, self.day)
        self.assertNotIn((day, task, 2001), answers)
        with reg._connection() as db:
            saved, current, status = db.execute(
                "SELECT s.issue_id,c.issue_id,s.status FROM service_confirmations s "
                "JOIN responsible_contacts c USING(service_id,task,telegram_id) WHERE s.task=?", (task,),
            ).fetchone()
        self.assertNotEqual(saved, current)
        self.assertEqual(status, "confirmed")

    def test_recreated_task_cannot_claim_a_previous_approval_even_for_the_same_account(self):
        reg, day, task = self.registry, self.day.isoformat(), "Повтор"
        reg.add_service_task(1001, "sound", task)
        reg.set_responsible_contact(1001, "sound", task, "Анна", 2001)
        slots = {day: {task: ["Анна"]}}
        reg.save_schedule_draft("sound", "2027-01", run_id=None, dates=[day],
                                tasks=[{"name": task, "needed": 1}], slots=slots, last_served={})
        reg.approve_schedule_plan(1001, "sound", "2027-01", slots, chat_id=None, message_id=None)
        reg.set_service_member_tasks(1001, "sound", "Анна", ["звук"])
        with reg._connection() as db:
            db.execute("DELETE FROM service_tasks WHERE service_id='sound' AND name=?", (task,))
        reg.add_service_task(1001, "sound", task)
        reg.set_responsible_contact(1001, "sound", task, "Анна", 2001)
        self.assertEqual(reg.one_off_contacts("sound", self.day)[task, "Анна"], {})
        with self.assertRaises(PermissionError):
            reg.set_confirmation("sound", day, task, 2001, "confirmed")

    def test_one_off_recipient_changes_without_editing_the_approved_snapshot(self):
        self.approve()
        day = self.day.isoformat()
        saved = [{"sunday": day, "date": day, "task": "звук", "key": "Анна",
                  "name": "Анна", "telegram_id": 2001}]
        with self.registry._connection() as db:
            db.execute("UPDATE schedule_plans SET approved_one_off_json=?", (json.dumps(saved),))

        async def load(*args, **kwargs):
            self.switch()
            return {"звук": ["Анна"]}, True

        with patch.object(app, "_load_service_task_assignments", side_effect=load):
            self.remind()
        contacts = self.registry.one_off_recipients("sound", self.day)["звук", "Анна"]
        self.assertEqual([contact["telegram_id"] for contact in contacts], [2002])
        from bot.schedule_plan import member_month_assignments
        _, dates, _ = member_month_assignments(
            self.registry, "sound", self.day, self.registry.readiness_people("sound"),
        )
        self.assertEqual(dates["Анна"], {self.day})
        self.assertEqual(self.registry.get_schedule_plan("sound", "2027-01")["approved_one_off"], saved)
        self.assertEqual(self.bot.send_message.await_args.args[0], 2002)

    def test_month_summary_follows_change_during_load_and_retains_original_receipt(self):
        self.registry.set_month_summary(2001, enabled=True)

        async def load(**kwargs):
            self.switch()
            return [ServiceEvent("sound", self.day, (ServiceAssignment("звук", "Анна"),))]

        def send():
            return asyncio.run(send_due_month_summaries(self.bot, self.registry, load, self.now, self.logger))

        self.assertEqual(send().sent, 1)
        self.assertEqual(self.bot.send_message.await_args.args[0], 2002)
        self.switch(2003)
        self.assertEqual(send().sent, 0)
        self.assertTrue(self.registry.is_month_summary_delivered(2002, "2027-01"))
        self.assertFalse(self.registry.is_month_summary_delivered(2003, "2027-01"))

    def test_pending_poll_reminder_follows_account_once(self):
        run = self.registry.create_readiness_run(
            "sound", "2027-01", status="open", dates=[self.day.isoformat()], poll_id="poll",
            deadline=self.now.isoformat(),
        )
        service = self.registry.get_service("sound")
        stale = readiness.summarize(self.registry, run, with_plan=False)
        self.switch()
        with patch.object(readiness, "summarize", return_value=stale):
            self.assertEqual(asyncio.run(readiness.send_reminders(
                self.bot, self.registry, run, service, timezone.utc, self.logger,
            )), 1)
        self.assertEqual(self.bot.send_message.await_args.args[0], 2002)
        self.switch(2003)
        self.assertEqual(asyncio.run(readiness.send_reminders(
            self.bot, self.registry, run, service, timezone.utc, self.logger,
        )), 0)
        self.assertEqual(self.registry.reminded_readiness_ids(run["id"]), {2002})

    def test_pending_poll_reminders_skip_excluded_member_and_new_voter_during_send(self):
        reg = self.registry
        reg.bind_service_member(1001, "sound", "Борис", 3001, tasks=["звук"])
        reg.bind_service_member(1001, "kitchen", "Борис", 3001, tasks=["старший"])
        reg.bind_service_member(1001, "sound", "Вера", 4001, tasks=["звук"])
        run = reg.create_readiness_run(
            "sound", "2027-01", status="open", dates=[self.day.isoformat()], poll_id="poll",
            deadline=self.now.isoformat(),
        )

        async def first_send(target, *args, **kwargs):
            if target == 2001:
                reg.remove_service_member(1001, "sound", "Борис")
                reg.record_readiness_answer("poll", 4001, "", "", [])

        self.bot.send_message.side_effect = first_send
        with patch.object(readiness, "summarize", wraps=readiness.summarize) as summarize:
            sent = asyncio.run(readiness.send_reminders(
                self.bot, reg, run, reg.get_service("sound"), timezone.utc, self.logger,
            ))
            summarize.assert_called_once()
        self.assertEqual(sent, 1)
        self.assertEqual(reg.reminded_readiness_ids(run["id"]), {2001})
        self.assertEqual(personal_accounts(reg, 3001), (3001,))
        self.assertEqual(readiness.summarize(reg, run).answered, {"Вера": []})

    def test_poll_rechecks_tasks_and_reuses_roster_until_it_changes(self):
        reg = self.registry
        reg.bind_service_member(1001, "sound", "Борис", 3001, tasks=["звук"])
        run = reg.create_readiness_run("sound", "2027-01", status="open", dates=[], poll_id="poll")
        cache = {}
        with patch.object(reg, "readiness_people", wraps=reg.readiness_people) as roster:
            for account in (2001, 3001):
                self.assertEqual(poll_reminder_recipient(reg, run, account, cache=cache), (account,))
            self.assertEqual(roster.call_count, 1)
            reg.set_service_member_tasks(1001, "sound", "Борис", [])
            self.assertFalse(poll_reminder_recipient(reg, run, 3001, cache=cache))
        reg.record_readiness_answer("poll", 3001, "", "", [])
        self.assertEqual([a["telegram_id"] for a in readiness.summarize(reg, run).outside], [3001])

    def test_unmigrated_poll_checks_direct_votes_and_membership(self):
        reg = ServiceRegistry(self.root / "legacy.sqlite3")
        reg.initialize(1001, -10001)
        reg.bind_service_member(1001, "sound", "Анна", 2001, tasks=["звук"])
        run = reg.create_readiness_run("sound", "2027-01", status="open", dates=[], poll_id="poll")
        cache = {}
        self.assertEqual(poll_reminder_recipient(reg, run, 2001, cache=cache), (2001,))
        reg.record_readiness_answer("poll", 2001, "", "", [])
        self.assertFalse(poll_reminder_recipient(reg, run, 2001, cache=cache))
        reg.record_readiness_answer("poll", 2001, "", "", None)
        self.assertEqual(poll_reminder_recipient(reg, run, 2001, cache=cache), (2001,))
        reg.remove_service_member(1001, "sound", "Анна")
        self.assertFalse(poll_reminder_recipient(reg, run, 2001, cache=cache))

    def test_pending_substitute_notice_follows_verified_chain_only(self):
        notice = replacement._notice("sound", 2001, "Замена", "заменяющий", recipient_role="substitute")
        self.registry.set_replacement(
            "sound", self.day.isoformat(), "звук", "Борис", "Анна", 2001, "", "admin", 1001,
            notices=[notice],
        )
        self.switch()
        self.switch(2003)
        for _ in range(2):
            asyncio.run(replacement.deliver_replacement_notices(self.bot, self.registry, self.logger))
        self.bot.send_message.assert_awaited_once_with(2003, "Замена", parse_mode=None)
        self.assertEqual(self.registry.list_replacements("sound", self.day.isoformat())[0]["telegram_id"], 2001)

    def test_vote_before_change_suppresses_poll_reminder_but_later_old_vote_does_not(self):
        run = self.registry.create_readiness_run(
            "sound", "2027-01", status="open", dates=[self.day.isoformat()], poll_id="poll",
            deadline=self.now.isoformat(),
        )
        service = self.registry.get_service("sound")
        self.registry.record_readiness_answer("poll", 2001, "", "", [self.day.isoformat()])
        self.switch()
        self.assertEqual(asyncio.run(readiness.send_reminders(
            self.bot, self.registry, run, service, timezone.utc, self.logger,
        )), 0)
        self.registry.record_readiness_answer("poll", 2001, "", "", [])
        summary = readiness.summarize(self.registry, run, with_plan=False)
        self.assertEqual([a["telegram_id"] for a in summary.outside], [2001])
        self.assertEqual([p["telegram_id"] for p in summary.not_answered], [2002])
        self.assertEqual(asyncio.run(readiness.send_reminders(
            self.bot, self.registry, run, service, timezone.utc, self.logger,
        )), 1)
        self.assertEqual(self.bot.send_message.await_args.args[0], 2002)

    def test_summary_and_auto_plan_keep_verified_ballot_through_account_changes(self):
        run = self.registry.create_readiness_run(
            "sound", "2027-01", status="open", dates=[self.day.isoformat()], poll_id="poll",
        )
        self.registry.record_readiness_answer("poll", 2001, "", "", [])
        before = self.registry.list_readiness_answers(run["id"])
        self.switch()
        self.switch(2003)
        for with_plan in (False, True):
            summary = readiness.summarize(self.registry, run, with_plan=with_plan)
            self.assertEqual(summary.answered, {"Анна": []})
            self.assertEqual(summary.answer_times, {"Анна": before[0]["answered_at"]})
            self.assertFalse(summary.outside)
            self.assertFalse(summary.not_answered)
            if with_plan:
                self.assertEqual(summary.plan_input.free["Анна"], frozenset())
                self.assertFalse(summary.plan.slots[self.day, "звук"])
        self.assertEqual(self.registry.list_readiness_answers(run["id"]), before)

    def test_most_recent_account_vote_wins_once_and_preserves_answer_order(self):
        run = self.registry.create_readiness_run(
            "sound", "2027-01", status="open", dates=[self.day.isoformat()], poll_id="poll",
        )
        self.registry.bind_service_member(1001, "sound", "Борис", 3001, tasks=["звук"])
        record = self.registry.record_readiness_answer
        record("poll", 2001, "", "", [])
        self.switch()
        record("poll", 3001, "", "", [])
        record("poll", 2002, "", "", [self.day.isoformat()])
        saved = self.registry.list_readiness_answers(run["id"])
        for current in (2002, 2003):
            if current == 2003:
                self.switch(current)
            summary = readiness.summarize(self.registry, run)
            self.assertEqual(summary.answered, {"Анна": [self.day.isoformat()], "Борис": []})
            self.assertFalse(summary.outside)
            self.assertFalse(summary.not_answered)
            self.assertEqual(summary.plan_input.answer_order, {"Борис": 0, "Анна": 1})
            self.assertEqual(summary.plan.slots[self.day, "звук"], ["Анна"])
            self.assertEqual(summary.free_count[self.day.isoformat()], 1)
            self.assertEqual(self.registry.list_readiness_answers(run["id"]), saved)

    def test_outside_vote_retry_keeps_original_time(self):
        run = self.registry.create_readiness_run(
            "kitchen", "2027-01", status="open", dates=[self.day.isoformat()], poll_id="outside",
        )
        record = self.registry.record_readiness_answer
        record("outside", 2001, "", "", [])
        before = self.registry.list_readiness_answers(run["id"])
        self.assertEqual(len(before), 1)
        record("outside", 2001, "", "", [])
        self.assertEqual(self.registry.list_readiness_answers(run["id"]), before)

    @patch("bot.service_registry._utc_now", return_value="2027-01-01T10:00:00+00:00")
    def test_return_does_not_restore_an_older_vote(self, _clock):
        run = self.registry.create_readiness_run(
            "sound", "2027-01", status="open", dates=[self.day.isoformat()], poll_id="poll",
        )
        record = self.registry.record_readiness_answer
        record("poll", 2001, "", "", [self.day.isoformat()])
        self.switch()
        record("poll", 2002, "", "", [])
        self.switch(2001)
        self.assertEqual(readiness.summarize(self.registry, run).answered, {"Анна": []})
        record("poll", 2001, "", "", [self.day.isoformat()])
        self.assertEqual(readiness.summarize(self.registry, run).answered, {"Анна": [self.day.isoformat()]})

    def test_withdrawal_suppresses_old_votes_even_after_return(self):
        run = self.registry.create_readiness_run(
            "sound", "2027-01", status="open", dates=[self.day.isoformat()], poll_id="poll",
        )
        record = self.registry.record_readiness_answer
        record("poll", 2001, "", "", [self.day.isoformat()])
        self.switch()
        record("poll", 2002, "", "", [])
        record("poll", 2002, "", "", None)
        for current in (2002, 2001):
            if current == 2001:
                self.switch(current)
            summary = readiness.summarize(self.registry, run)
            self.assertFalse(summary.answered)
            self.assertFalse(summary.outside)
            self.assertEqual([p["telegram_id"] for p in summary.not_answered], [current])
            self.assertTrue(poll_reminder_recipient(self.registry, run, current))
        self.rejoin()
        summary = readiness.summarize(self.registry, run)
        self.assertFalse(summary.answered)
        self.assertFalse(summary.outside)
        self.assertEqual([p["telegram_id"] for p in summary.not_answered], [2001])
        record("poll", 2001, "", "", [self.day.isoformat()])
        self.assertEqual(readiness.summarize(self.registry, run).answered, {"Анна": [self.day.isoformat()]})

    def rejoin(self):
        self.registry.remove_service_member(1001, "sound", "Анна")
        self.registry.bind_service_member(1001, "sound", "Анна", 2001, tasks=["звук"], from_assignment=True)

    @patch("bot.service_registry._utc_now", return_value="2027-01-01T10:00:00+00:00")
    def test_return_to_one_service_requires_its_own_fresh_vote_even_on_the_same_account(self, _clock):
        reg, dates = self.registry, [self.day.isoformat()]
        reg.bind_service_member(1001, "kitchen", "Аня", 2001, tasks=["старший"], from_assignment=True)
        sound, kitchen = [
            reg.create_readiness_run(sid, "2027-01", status="open", dates=dates, poll_id=sid,
                                     deadline=self.now.isoformat())
            for sid in ("sound", "kitchen")
        ]
        for sid in ("sound", "kitchen"):
            reg.record_readiness_answer(sid, 2001, "", "", dates)
        before = reg.list_readiness_answers(sound["id"])
        self.rejoin()
        self.assertEqual(reg.list_readiness_answers(sound["id"]), before)
        self.assertEqual(readiness.summarize(reg, kitchen, with_plan=False).answered, {"Аня": dates})
        summary = readiness.summarize(reg, sound)
        self.assertFalse(summary.answered)
        self.assertFalse(summary.outside)
        self.assertEqual([p["telegram_id"] for p in summary.not_answered], [2001])
        self.assertEqual(asyncio.run(readiness.send_reminders(
            self.bot, reg, sound, reg.get_service("sound"), timezone.utc, self.logger,
        )), 1)
        self.assertEqual(self.bot.send_message.await_args.args[0], 2001)
        cache = {}
        self.assertTrue(poll_reminder_recipient(reg, sound, 2001, cache=cache))
        reg.record_readiness_answer("sound", 2001, "", "", dates)
        self.assertFalse(poll_reminder_recipient(reg, sound, 2001, cache=cache))
        self.assertEqual(readiness.summarize(reg, sound).answered, {"Анна": dates})
        fresh = reg.list_readiness_answers(sound["id"])
        reg.record_readiness_answer("sound", 2001, "", "", dates)
        self.assertEqual(reg.list_readiness_answers(sound["id"]), fresh)
        self.rejoin()
        self.assertTrue(poll_reminder_recipient(reg, sound, 2001, cache=cache))
        self.assertFalse(readiness.summarize(reg, sound).answered)
        self.assertEqual(reg.reminded_readiness_ids(sound["id"]), {2001})

    def test_other_service_keeps_account_chain_but_only_its_own_votes(self):
        reg, dates = self.registry, [self.day.isoformat()]
        reg.bind_service_member(1001, "kitchen", "Аня", 2001, tasks=["старший"], from_assignment=True)
        sound, kitchen = [
            reg.create_readiness_run(sid, "2027-01", status="open", dates=dates, poll_id=sid)
            for sid in ("sound", "kitchen")
        ]
        for sid in ("sound", "kitchen"):
            reg.record_readiness_answer(sid, 2001, "", "", dates)
        self.switch()
        cache = {}
        self.assertFalse(poll_reminder_recipient(reg, sound, 2002, cache=cache))
        reg.remove_service_member(1001, "sound", "Анна")
        reg.record_readiness_answer("sound", 2002, "", "", [])
        self.assertFalse(poll_reminder_recipient(reg, sound, 2002, cache=cache))
        reg.record_readiness_answer("sound", 9001, "", "", dates)
        before = reg.list_readiness_answers(sound["id"])
        reg.bind_service_member(1001, "sound", "Анна", 2002, tasks=["звук"], from_assignment=True)
        summary = readiness.summarize(reg, sound)
        self.assertFalse(summary.answered)
        self.assertEqual([a["telegram_id"] for a in summary.outside], [9001])
        self.assertEqual([p["telegram_id"] for p in summary.not_answered], [2002])
        self.assertEqual(reg.list_readiness_answers(sound["id"]), before)
        self.assertEqual(poll_reminder_recipient(reg, sound, 2002, cache=cache), (2002, 2001))
        self.assertEqual(readiness.summarize(reg, kitchen, with_plan=False).answered, {"Аня": dates})
        self.assertFalse(poll_reminder_recipient(reg, kitchen, 2002))
        reg.record_readiness_answer("sound", 2002, "", "", [])
        self.switch(2003)
        self.assertEqual(readiness.summarize(reg, sound).answered, {"Анна": []})
        self.assertFalse(poll_reminder_recipient(reg, sound, 2003, cache=cache))

    @patch("bot.service_registry._utc_now", return_value="2027-01-01T10:00:00+00:00")
    def test_confirmed_return_requires_fresh_ballot_even_for_identical_answer(self, _clock):
        reg, dates = self.registry, [self.day.isoformat()]
        run = reg.create_readiness_run("sound", "2027-01", status="open", dates=dates, poll_id="poll")
        reg.record_readiness_answer("poll", 2001, "", "", dates)
        saved = reg.list_readiness_answers(run["id"])
        self.rejoin()
        self.assertFalse(readiness.summarize(reg, run).answered)
        self.assertEqual(poll_reminder_recipient(reg, run, 2001), (2001,))
        self.assertEqual(reg.list_readiness_answers(run["id"]), saved)
        reg.record_readiness_answer("poll", 2001, "", "", dates)
        self.assertEqual(reg.list_readiness_answers(run["id"]), saved)
        self.assertEqual(readiness.summarize(reg, run).answered, {"Анна": dates})
        self.assertFalse(poll_reminder_recipient(reg, run, 2001))
        self.switch()
        self.assertEqual(readiness.summarize(reg, run).answered, {"Анна": dates})
        self.assertFalse(poll_reminder_recipient(reg, run, 2002))

    def test_pre_exclusion_vote_does_not_follow_account_change_or_suppress_reminder(self):
        reg, dates = self.registry, [self.day.isoformat()]
        run = reg.create_readiness_run(
            "sound", "2027-01", status="open", dates=dates, poll_id="poll", deadline=self.now.isoformat(),
        )
        reg.record_readiness_answer("poll", 2001, "", "", dates)
        self.rejoin()
        self.switch()
        summary = readiness.summarize(reg, run)
        self.assertFalse(summary.answered)
        self.assertFalse(summary.outside)
        self.assertEqual([p["telegram_id"] for p in summary.not_answered], [2002])
        self.assertEqual(asyncio.run(readiness.send_reminders(
            self.bot, reg, run, reg.get_service("sound"), timezone.utc, self.logger,
        )), 1)
        self.assertEqual(self.bot.send_message.await_args.args[0], 2002)

    def test_clock_rollback_does_not_move_a_vote_to_an_old_period(self):
        run = self.registry.create_readiness_run(
            "sound", "2027-01", status="open", dates=[self.day.isoformat()], poll_id="poll",
        )
        record = self.registry.record_readiness_answer
        record("poll", 2001, "", "", [self.day.isoformat()])
        self.switch()
        with patch("bot.service_registry._utc_now", return_value="2020-01-01T10:00:00+00:00"):
            record("poll", 2002, "", "", [])
        self.assertEqual(readiness.summarize(self.registry, run).answered, {"Анна": []})

    def test_identical_outside_ballot_requires_fresh_answer_after_binding(self):
        run = self.registry.create_readiness_run(
            "sound", "2027-01", status="open", dates=[self.day.isoformat()], poll_id="poll",
        )
        record = self.registry.record_readiness_answer
        with patch("bot.service_registry._utc_now", return_value="2027-01-01T10:00:00+00:00"):
            record("poll", 2002, "", "", [])
            self.switch()
            summary = readiness.summarize(self.registry, run)
            self.assertFalse(summary.answered)
            self.assertEqual([a["telegram_id"] for a in summary.outside], [2002])
            self.assertEqual(poll_reminder_recipient(self.registry, run, 2002), (2002, 2001))
            record("poll", 2002, "", "", [])
            self.assertEqual(readiness.summarize(self.registry, run).answered, {"Анна": []})
        before = self.registry.list_readiness_answers(run["id"])
        record("poll", 2002, "", "", [])
        self.assertEqual(self.registry.list_readiness_answers(run["id"]), before)

    def test_cached_withdrawals_refresh_during_delivery(self):
        from bot import personal_delivery as delivery
        run = self.registry.create_readiness_run(
            "sound", "2027-01", status="open", dates=[self.day.isoformat()], poll_id="poll",
        )
        record = self.registry.record_readiness_answer
        record("poll", 2001, "", "", [])
        self.switch()
        cache = {}
        with patch.object(delivery, "_withdrawals", wraps=delivery._withdrawals) as reads:
            for _ in range(2):
                self.assertFalse(delivery.poll_reminder_recipient(self.registry, run, 2002, cache=cache))
            self.assertEqual(reads.call_count, 1)
        record("poll", 2002, "", "", None)
        self.assertTrue(delivery.poll_reminder_recipient(self.registry, run, 2002, cache=cache))

    def test_closed_account_without_explicit_change_is_never_redirected(self):
        self.switch()
        with self.registry._connection() as db:
            db.execute("DELETE FROM configuration_audit WHERE action='team_telegram_bound'")
        self.assertEqual(personal_accounts(self.registry, 2001), ())
        self.assertEqual(personal_accounts(self.registry, 2002), (2002,))

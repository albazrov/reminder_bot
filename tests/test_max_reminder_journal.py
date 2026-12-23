"""Журнал групповых напоминаний MAX и подтверждения от API."""
import asyncio
import json
import sqlite3
import unittest
from datetime import datetime, time, timedelta, timezone
from unittest.mock import MagicMock, patch

from bot.max_api import MaxAPIError, MaxHTTPError
from bot import app, reminder_journal
from bot.service_registry import ServiceRegistry
from bot.ui import user_link
from bot.report_server import report, message_body
from tests import test_reminder_task_day as task_day
from tests.test_max_api import mock_max


class MaxReminderJournalTest(unittest.TestCase):
    def setUp(self):
        self.fixture = task_day.TaskDayProcessingTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.registry = self.fixture.registry
        self.client, self.session, self.response = mock_max()
        self.registry.max_client = self.client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(task_day.SUPER, "sound"), -9001, "Команда",
        )
        link, = self.registry.pending_max_messages()
        self.registry.advance_max_message(link["id"])
        self.rule = self.fixture.reminder("спевка")
        self.logger = MagicMock()

    def queue(self, text="Напоминание", ttl=3):
        return self.registry.queue_manual_max_reminder(
            "sound", -9001, "request", text, reminder_id=self.rule,
            event_date=task_day.WEDNESDAY.isoformat(), ttl_hours=ttl,
        )

    def deliver(self):
        return asyncio.run(self.client.deliver(self.registry, self.logger))

    def journal(self):
        with self.registry._connection(notify=False) as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM reminder_journal WHERE channel='max' ORDER BY id"
            )]

    def history(self, delivery):
        with self.registry._connection(notify=False) as db:
            return [row[0] for row in db.execute(
                "SELECT status FROM reminder_journal_events WHERE delivery_id=? ORDER BY id", (delivery,),
            )]

    def reject_history(self):
        with self.registry._connection(notify=False) as db:
            db.execute("""CREATE TRIGGER reject_max_sent BEFORE INSERT ON reminder_journal_events
                          WHEN NEW.status='sent' BEGIN SELECT RAISE(ABORT,'history unavailable'); END""")

    def reject_receipt_update(self):
        with self.registry._connection(notify=False) as db:
            db.execute("""CREATE TRIGGER reject_max_receipt BEFORE UPDATE OF sent_at ON reminder_journal
                          WHEN NEW.channel='max' BEGIN SELECT RAISE(ABORT,'unavailable'); END""")

    def recover_max_receipt(self):
        with self.registry._connection(notify=False) as db:
            pending, = db.execute("SELECT * FROM max_pending_receipts").fetchall()
            db.execute("DROP TRIGGER reject_max_receipt")
        # Only the queue and the database survive a restart.
        self.restart()
        reminder_journal.recover_interrupted(self.registry)
        row, = self.journal()
        self.assertEqual(row["message_id"], pending["message_id"])
        self.assertEqual(row["sent_at"], pending["sent_at"])
        self.assertEqual(datetime.fromisoformat(row["delete_at"]) - datetime.fromisoformat(row["sent_at"]),
                         timedelta(hours=3))
        self.assertEqual(self.history(row["id"]), ["queued", "sent", "delete_pending"])
        with self.registry._connection(notify=False) as db:
            self.assertFalse(db.execute("SELECT 1 FROM max_pending_receipts").fetchone())

    def restart(self):
        self.registry = self.fixture.registry = ServiceRegistry(self.registry.path)
        self.registry.initialize(task_day.SUPER, -10001)
        self.registry.max_client = self.client
        reminder_journal.recover_interrupted(self.registry)

    def test_manual_cursor_rollback_does_not_repeat_post_after_restart(self):
        self.queue()
        with self.registry._connection(notify=False) as db:
            db.execute("""CREATE TRIGGER reject_cursor BEFORE UPDATE OF next_part ON max_messages
                          BEGIN SELECT RAISE(ROLLBACK,'cursor unavailable'); END""")
        self.assertFalse(self.deliver())
        with self.assertLogs("bot.service_registry", level="WARNING"):
            self.restart()
            self.assertFalse(self.deliver())
        with self.registry._connection(notify=False) as db:
            db.execute("DROP TRIGGER reject_cursor")
        self.restart()
        self.assertTrue(self.deliver())
        self.session.request.assert_called_once()
        row, = self.journal()
        self.assertEqual((row["message_id"], row["status"]), ("m", "delete_pending"))
        self.assertFalse(self.registry.pending_max_messages())

    def test_auto_cursor_rollback_resumes_at_second_part_after_restart(self):
        self.registry.set_group_chat(task_day.SUPER, "sound", None, enabled=True)
        self.registry.set_group_reminder_ttl(task_day.SUPER, self.rule, 3)
        with self.registry._connection(notify=False) as db:
            db.execute("""CREATE TRIGGER reject_cursor BEFORE UPDATE OF next_part ON max_group_reminder_parts
                          BEGIN SELECT RAISE(ROLLBACK,'cursor unavailable'); END""")
        assignments = {"спевка": [f"{i} " + "Я" * 230 for i in range(20)]}
        with patch.object(self.client, "send_message", side_effect=["one", "two"]) as send:
            self.fixture.process(self.rule, task_day.WEDNESDAY, assignments)
            with self.assertLogs("bot.service_registry", level="WARNING"):
                self.restart()
                self.fixture.process(self.rule, None, assignments)
            self.assertEqual(send.await_count, 1)
            with self.registry._connection(notify=False) as db:
                db.execute("DROP TRIGGER reject_cursor")
            self.restart()
            self.fixture.process(self.rule, None, assignments)
            first, second = self.journal()
            self.assertEqual([call.args[1] for call in send.await_args_list], [first["body"], second["body"]])
        self.assertEqual([first["message_id"], second["message_id"]], ["one", "two"])
        self.assertFalse(self.registry.pending_max_group_reminders())

    def test_manual_receipt_update_failure_keeps_cursor_and_recovers_after_restart(self):
        self.queue()
        self.reject_receipt_update()
        with self.assertLogs("bot.service_registry", level="WARNING"):
            self.deliver()
            self.deliver()
            self.registry.close_obsolete_max_journal_entries()
        self.assertFalse(self.registry.pending_max_messages())
        self.assertEqual(self.journal()[0]["status"], "queued")
        self.recover_max_receipt()
        self.assertTrue(self.deliver())
        self.session.request.assert_called_once()

    def test_auto_receipt_update_failure_keeps_cursor_and_recovers_after_restart(self):
        self.registry.set_group_chat(task_day.SUPER, "sound", None, enabled=True)
        self.registry.set_group_reminder_ttl(task_day.SUPER, self.rule, 3)
        self.reject_receipt_update()
        with self.assertLogs("bot.service_registry", level="WARNING"):
            self.fixture.process(self.rule, task_day.WEDNESDAY, {"спевка": ["А"]})
            self.fixture.process(self.rule, None, {"спевка": ["А"]})
            self.registry.close_obsolete_max_journal_entries()
        self.assertTrue(self.registry.is_group_reminder_delivered(
            self.rule, task_day.WEDNESDAY.isoformat(), "max:-9001",
        ))
        self.recover_max_receipt()
        self.fixture.process(self.rule, None, {"спевка": ["А"]})
        self.session.request.assert_called_once()

    def test_manual_cursor_failure_blocks_repost_until_database_recovers(self):
        self.queue()
        with patch.object(self.registry, "advance_max_message", side_effect=sqlite3.OperationalError("locked")):
            self.assertFalse(self.deliver())
            with self.assertLogs("bot.service_registry", level="WARNING"):
                self.assertFalse(self.deliver())
        self.assertTrue(self.registry.pending_manual_max_receipts)
        self.assertTrue(self.deliver())
        self.assertFalse(self.registry.pending_manual_max_receipts)
        self.assertEqual(self.journal()[0]["message_id"], "m")
        self.session.request.assert_called_once()

    def test_auto_cursor_failure_blocks_repost_and_rechecks_render_on_recovery(self):
        self.registry.set_group_chat(task_day.SUPER, "sound", None, enabled=True)
        with patch.object(self.registry, "advance_max_group_reminder", side_effect=sqlite3.OperationalError("locked")):
            self.fixture.process(self.rule, task_day.WEDNESDAY, {"спевка": ["А"]})
            with self.assertLogs("bot.service_registry", level="WARNING"):
                self.fixture.process(self.rule, None, {"спевка": ["А"]})
        self.assertTrue(self.registry.pending_group_max_receipts)
        self.fixture.process(self.rule, None, {"спевка": ["А"]})
        self.assertFalse(self.registry.pending_group_max_receipts)
        self.assertEqual(self.journal()[0]["message_id"], "m")
        self.assertTrue(self.registry.is_group_reminder_delivered(
            self.rule, task_day.WEDNESDAY.isoformat(), "max:-9001",
        ))
        self.session.request.assert_called_once()

    def check_recovered_history(self):
        with self.registry._connection(notify=False) as db:
            db.execute("DROP TRIGGER reject_max_sent")
        for _ in range(2):
            reminder_journal.prune_bodies(self.registry, datetime.now(timezone.utc))
        for row in self.journal():
            self.assertFalse(row["receipt_pending"])
            self.assertEqual(self.history(row["id"])[-2:], ["sent", "delete_pending"])
            self.assertEqual(self.history(row["id"]).count("sent"), 1)

    def test_manual_receipt_survives_history_failure_without_reposting(self):
        self.queue()
        self.reject_history()
        with self.assertLogs("bot.service_registry", level="WARNING"):
            self.assertTrue(self.deliver())
        self.assertTrue(self.deliver())
        self.session.request.assert_called_once()
        self.assertFalse(self.registry.pending_max_messages())
        row, = self.journal()
        self.assertEqual((row["status"], row["message_id"], row["receipt_pending"]), ("delete_pending", "m", 1))
        self.assertTrue(row["delete_at"])
        self.assertEqual(self.history(row["id"]), ["queued"])
        self.check_recovered_history()

    def test_auto_cursor_and_completion_survive_history_failure_without_reposting(self):
        self.registry.set_group_chat(task_day.SUPER, "sound", None, enabled=True)
        self.registry.set_group_reminder_ttl(task_day.SUPER, self.rule, 3)
        self.reject_history()
        assignments = {"спевка": [f"{i} " + "Я" * 230 for i in range(20)]}
        with patch.object(self.client, "send_message", side_effect=["one", MaxHTTPError(503), "two"]) as send:
            with self.assertLogs("bot.service_registry", level="WARNING"):
                self.fixture.process(self.rule, task_day.WEDNESDAY, assignments)
                self.fixture.process(self.rule, None, assignments)
            self.fixture.process(self.rule, None, assignments)
            first, second = self.journal()
            self.assertEqual([call.args[1] for call in send.await_args_list],
                             [first["body"], second["body"], second["body"]])
        self.assertTrue(self.registry.is_group_reminder_delivered(
            self.rule, task_day.WEDNESDAY.isoformat(), "max:-9001",
        ))
        self.assertFalse(self.registry.pending_max_group_reminders())
        self.assertEqual([first["message_id"], second["message_id"]], ["one", "two"])
        for row in (first, second):
            self.assertTrue(row["delete_at"])
            self.assertEqual(row["receipt_pending"], 1)
        self.check_recovered_history()

    def test_receipt_without_explicit_time_keeps_ttl(self):
        self.queue()
        item, = self.registry.pending_max_messages()
        self.registry.advance_max_message(item["id"], index=0, mid="manual")
        day = task_day.WEDNESDAY
        key = self.rule, day.isoformat(), -9001
        self.registry.set_group_reminder_ttl(task_day.SUPER, self.rule, 3)
        _, _, generation = self.registry.prepare_max_group_reminder(
            *key, ["Часть"], run_date=day, ordinary_only=False,
        )
        self.registry.advance_max_group_reminder(*key, 0, generation=generation, complete=True, mid="auto")
        self.assertEqual([row["message_id"] for row in self.journal()], ["manual", "auto"])
        for row in self.journal():
            self.assertEqual(datetime.fromisoformat(row["delete_at"]) - datetime.fromisoformat(row["sent_at"]),
                             timedelta(hours=3))

    def test_manual_parts_resume_from_first_failure_and_keep_the_original_ttl(self):
        self.assertTrue(self.queue(user_link(112233, "Имя") + "\n" + "Я" * 3800 + "\n" + "Б" * 300))
        self.assertFalse(self.queue("Повторное нажатие"))
        self.assertEqual([row["status"] for row in self.journal()], ["queued", "queued"])
        bodies = [row["body"] for row in self.journal()]
        self.assertTrue(bodies[0].startswith("Имя\n"))
        self.registry.set_group_reminder_ttl(task_day.SUPER, self.rule, 17)
        with patch.object(self.client, "send_message", side_effect=["one", MaxHTTPError(503), "two"]) as send:
            self.assertFalse(self.deliver())
            self.assertEqual([row["status"] for row in self.journal()], ["delete_pending", "send_retry"])
            queued, = self.registry.pending_max_messages()
            self.assertEqual(json.loads(queued["parts_json"]), ["", bodies[1]])
            self.registry.close_obsolete_max_journal_entries()
            self.assertTrue(self.deliver())
            self.assertEqual(send.await_count, 3)
            self.assertEqual([call.args[1] for call in send.await_args_list], [*bodies, bodies[1]])
        first, second = self.journal()
        self.assertEqual([first["body"], second["body"]], bodies)
        self.assertEqual([first["message_id"], second["message_id"]], ["one", "two"])
        self.assertEqual(self.history(second["id"]), ["queued", "send_retry", "sent", "delete_pending"])
        for row in (first, second):
            self.assertEqual((row["source"], row["chat_id"], row["ttl_hours"]), ("manual", -9001, 3))
            self.assertEqual(
                datetime.fromisoformat(row["delete_at"]) - datetime.fromisoformat(row["sent_at"]),
                timedelta(hours=3),
            )

    def test_manual_without_ttl_keeps_the_api_mid_without_scheduling_deletion(self):
        self.queue(ttl=None)
        self.assertTrue(self.deliver())
        row, = self.journal()
        self.assertEqual((row["status"], row["message_id"]), ("sent", "m"))
        self.assertIsNone(row["delete_at"])

    def test_replaced_auto_version_closes_only_obsolete_parts(self):
        day = task_day.WEDNESDAY
        key = self.rule, day.isoformat(), -9001
        self.registry.set_group_reminder_default_ttl(task_day.SUPER, "sound", 7)
        self.registry.defer_max_group_reminder(*key, day, False, day)
        self.assertIsNone(self.journal()[0]["body"])
        self.registry.set_group_reminder_ttl(task_day.SUPER, self.rule, 17)
        for parts in (["Первая", "Вторая"], ["Уточнение"]):
            self.registry.prepare_max_group_reminder(*key, parts, run_date=day, ordinary_only=False)
        data = report(self.registry.path, {}, timezone.utc)
        card, = data["cards"]
        self.assertEqual(card["ttl_hours"], 17)
        self.assertEqual(len(card["deliveries"]), 1)
        self.assertEqual(data["counts"]["error"], 0)
        self.assertEqual(message_body(self.registry.path, card["id"])["body"], "Уточнение")
        self.registry.close_obsolete_max_journal_entries()
        self.assertEqual(
            [(row["status"], row["ttl_hours"]) for row in self.journal()],
            [("send_failed", 7), ("send_failed", 7), ("queued", 17)],
        )
        self.assertEqual([row["body"] for row in self.journal()], ["Первая", "Вторая", "Уточнение"])

    def test_auto_correction_preserves_accepted_text_and_records_rendered_update(self):
        day = task_day.WEDNESDAY
        key = self.rule, day.isoformat(), -9001

        def prepare(parts):
            return self.registry.prepare_max_group_reminder(
                *key, parts, run_date=day, ordinary_only=False, grouped_text=True,
            )

        _, _, generation = prepare(["Принятая часть", "Устаревшая часть"])
        self.registry.advance_max_group_reminder(
            *key, 0, generation=generation, complete=False, mid="one", sent_at=datetime.now(timezone.utc),
        )
        rendered, first, _ = prepare(["Обновлённое назначение"])
        self.assertEqual(first, 1)
        self.assertIn("Уточнение к напоминанию", rendered[first])
        self.registry.close_obsolete_max_journal_entries()
        self.assertEqual(
            [(row["status"], row["body"]) for row in self.journal()],
            [("sent", "Принятая часть"), ("send_failed", "Устаревшая часть"), ("queued", rendered[first])],
        )

    def test_expiry_closes_disabled_queue_after_local_deadline_and_preserves_receipts(self):
        day = task_day.WEDNESDAY
        deadline = day + timedelta(days=2)
        key = self.rule, day.isoformat(), -9001
        _, _, generation = self.registry.prepare_max_group_reminder(
            *key, ["Принято", "Повтор", "Ожидает"], run_date=day, ordinary_only=False, last_day=deadline,
        )
        self.registry.advance_max_group_reminder(
            *key, 0, generation=generation, complete=False, mid="one", sent_at=datetime.now(timezone.utc),
        )
        self.registry.retry_max_group_reminder(*key, "http_429", generation=generation)
        self.registry.update_group_reminder(task_day.SUPER, self.rule, enabled=False)
        self.assertFalse(self.registry.pending_max_group_reminders())
        before = self.journal()
        self.assertEqual([row["status"] for row in before], ["sent", "send_retry", "queued"])
        midnight = datetime.combine(deadline + timedelta(days=1), time(), timezone(timedelta(hours=3)))

        def expire(now):
            asyncio.run(app._expire_group_reminder_messages(
                MagicMock(), self.registry, task_day.SUPER, now, self.logger,
            ))

        expire(midnight - timedelta(seconds=1))
        self.assertEqual(self.journal(), before)
        self.assertTrue(self.registry.max_group_reminder_pending(*key))
        expire(midnight)
        expire(midnight)
        self.assertFalse(self.registry.max_group_reminder_pending(*key))
        accepted, retry, queued = self.journal()
        self.assertEqual(accepted, before[0])
        for row in (retry, queued):
            self.assertEqual(row["status"], "send_failed")
            self.assertTrue(row["body_until"])
            self.assertEqual(self.history(row["id"]).count("send_failed"), 1)
        reminder_journal.prune_bodies(self.registry, datetime.now(timezone.utc) + timedelta(days=8))
        self.assertTrue(all(row["body"] is None for row in self.journal()))

    def test_expiry_preserves_live_range_for_retry_after_schedule_extension(self):
        day = task_day.SUNDAY
        key = self.rule, day.isoformat(), -9001
        self.registry.defer_max_group_reminder(*key, day, False, day)
        self.registry.close_obsolete_max_journal_entries(day + timedelta(days=1))
        self.assertTrue(self.registry.max_group_reminder_pending(*key))
        self.registry.close_obsolete_max_journal_entries(day + timedelta(days=7))
        self.assertFalse(self.registry.max_group_reminder_pending(*key))

    def test_rescheduled_occurrences_have_separate_cards_and_share_plan_across_retries(self):
        day = datetime.now(timezone.utc).date() + timedelta(days=3)
        key = self.rule, day.isoformat(), -9001
        plan = datetime.combine(day, time(10), timezone(timedelta(hours=3)))
        later = plan + timedelta(hours=1)
        now = datetime.now(timezone.utc)

        def telegram(when, mid, body):
            with self.registry._connection(notify=False) as db:
                delivery = reminder_journal.enqueue(
                    db, "sound", self.rule, day.isoformat(), "telegram", "auto", None, planned_at=when,
                )
                reminder_journal.set_body(db, delivery, body)
                reminder_journal.sent(db, delivery, -20002, mid, now)

        def prepare(parts):
            return self.registry.prepare_max_group_reminder(
                *key, parts, run_date=day, ordinary_only=False, grouped_text=True, planned_at=later,
            )

        self.registry.defer_max_group_reminder(*key, day, False, day, planned_at=plan)
        telegram(plan.astimezone(timezone.utc), 1, "Первое")
        _, _, generation = prepare(["Начало", "Конец"])
        self.registry.advance_max_group_reminder(
            *key, 0, generation=generation, complete=False, mid="one", sent_at=now,
        )
        self.registry.retry_max_group_reminder(*key, "http_429", generation=generation)
        _, index, correction = prepare(["Уточнение"])
        self.assertNotEqual(correction, generation)
        self.assertEqual(prepare(["Уточнение"])[2], correction)
        self.registry.advance_max_group_reminder(
            *key, index, generation=correction, complete=True, mid="two", sent_at=now,
        )
        self.registry.update_group_reminder(task_day.SUPER, self.rule, time="11:00")
        self.registry.defer_max_group_reminder(*key, day, False, day, planned_at=later)
        telegram(later, 2, "Второе")
        prepare(["Новая отправка"])
        self.assertEqual([row["planned_at"] for row in self.journal()],
                         [reminder_journal.stamp(plan)] * 3 + [reminder_journal.stamp(later)])
        cards = report(self.registry.path, {}, timezone.utc)["cards"]
        self.assertEqual(len(cards), 2)
        for card, when, body in zip(cards, (later, plan), ("Второе", "Первое")):
            self.assertEqual(card["planned_at"], reminder_journal.stamp(when))
            self.assertEqual({row["channel"] for row in card["deliveries"]}, {"telegram", "max"})
            self.assertEqual(message_body(self.registry.path, card["id"])["body"], body)

    def test_permanent_rejection_closes_unsent_parts_and_hides_api_details(self):
        self.queue("Я" * 4100)
        with patch.object(self.client, "send_message", side_effect=MaxAPIError("PRIVATE")):
            self.assertFalse(self.deliver())
        self.assertNotIn("PRIVATE", str(self.logger.mock_calls))
        self.assertNotIn("PRIVATE", str(self.journal()))
        self.response.status = 400
        self.assertFalse(self.deliver())
        self.assertEqual([row["status"] for row in self.journal()], ["send_failed", "send_failed"])
        self.assertFalse(self.registry.pending_max_messages())
        with self.registry._connection(notify=False) as db:
            self.assertIsNone(db.execute(
                "SELECT parts_json FROM max_messages WHERE event_key LIKE 'manual:%'"
            ).fetchone()[0])

    def test_accepted_without_mid_is_not_reposted_after_a_database_retry(self):
        self.queue()
        self.response.json.return_value = {"message": {"body": {}}}
        advance = self.registry.advance_max_message
        calls = 0

        def busy_once(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise sqlite3.OperationalError("locked")
            advance(*args, **kwargs)

        with patch.object(self.registry, "advance_max_message", side_effect=busy_once):
            self.assertTrue(self.deliver())
            self.assertTrue(self.deliver())
        self.session.request.assert_called_once()
        row, = self.journal()
        self.assertEqual(row["status"], "untracked")
        self.assertIsNone(row["delete_at"])

    def test_automatic_parts_default_ttl_retry_and_no_repost(self):
        self.registry.set_group_reminder_default_ttl(task_day.SUPER, "sound", 7)
        assignments = {"спевка": [f"{i} " + "Я" * 230 for i in range(20)]}
        with patch.object(self.client, "send_message", side_effect=["one", MaxHTTPError(429), "two"]) as send:
            self.fixture.process(self.rule, task_day.WEDNESDAY, assignments)
            first, second = self.journal()
            self.assertEqual((first["status"], second["status"]), ("delete_pending", "send_retry"))
            self.assertEqual(second["reason"], "http_429")
            self.registry.close_obsolete_max_journal_entries()
            self.fixture.process(self.rule, None, assignments)
            self.assertEqual(send.await_count, 3)
            self.assertEqual(
                [call.args[1] for call in send.await_args_list],
                [first["body"], second["body"], second["body"]],
            )
        first, second = self.journal()
        self.assertEqual([first["message_id"], second["message_id"]], ["one", "two"])
        for row in (first, second):
            self.assertEqual(row["source"], "auto")
            self.assertEqual(row["ttl_hours"], 7)
            self.assertEqual(row["status"], "delete_pending")

    def test_accepted_post_survives_queue_replacement(self):
        self.registry.set_group_reminder_default_ttl(task_day.SUPER, "sound", 7)
        self.registry.set_group_reminder_ttl(task_day.SUPER, self.rule, 5)

        async def change_queue(*args, **kwargs):
            self.registry.discard_max_group_reminder(self.rule, task_day.WEDNESDAY.isoformat(), -9001)
            self.registry.close_obsolete_max_journal_entries()
            return "accepted"

        with patch.object(self.client, "send_message", side_effect=change_queue):
            self.fixture.process(self.rule, task_day.WEDNESDAY, {"спевка": ["А"]})
        row, = self.journal()
        self.assertEqual((row["message_id"], row["status"], row["ttl_hours"]), ("accepted", "delete_pending", 5))
        self.assertFalse(self.registry.is_group_reminder_delivered(
            self.rule, task_day.WEDNESDAY.isoformat(), "max:-9001",
        ))

    def test_rebind_closes_only_pending_manual_messages(self):
        self.queue()
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(task_day.SUPER, "sound"), -9002, "Новый чат",
        )
        pending = self.registry.pending_max_link(task_day.SUPER, "sound")
        self.registry.confirm_max_link(task_day.SUPER, "sound", pending["digest"][:12])
        self.registry.close_obsolete_max_journal_entries()
        self.registry.close_obsolete_max_journal_entries()
        row, = self.journal()
        self.assertEqual(self.history(row["id"]), ["queued", "send_failed"])

    def test_delete_uses_mid_and_requires_explicit_confirmation(self):
        self.response.json.return_value = {"success": True}
        self.assertTrue(asyncio.run(self.client.delete_message("mid.123")))
        request = self.session.request.call_args
        self.assertEqual(request.args, ("DELETE", "https://platform-api2.max.ru/messages"))
        self.assertEqual(request.kwargs["params"], {"message_id": "mid.123"})
        for value in (False, "false", 1, None):
            self.response.json.return_value = {"success": value, "message": "PRIVATE"}
            with self.assertRaises(MaxAPIError) as failure:
                asyncio.run(self.client.delete_message("mid.123"))
            self.assertNotIn("PRIVATE", str(failure.exception))
        self.response.json.return_value = {"success": False, "code": "not.found"}
        with self.assertRaises(MaxHTTPError) as missing:
            asyncio.run(self.client.delete_message("mid.123"))
        self.assertEqual(missing.exception.status, 404)

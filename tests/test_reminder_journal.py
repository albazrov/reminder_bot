import asyncio
import hashlib
import hmac
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlencode

from aiohttp.test_utils import TestClient, TestServer
from aiogram.exceptions import TelegramBadRequest

from bot import reminder_journal as journal
from bot.group_send import send_to_service_group
from bot.max_api import MaxHTTPError
from bot.report_server import create_app, message_body, report
from bot.service_registry import ServiceRegistry


def signed(uid=1001, age=0):
    data = {"auth_date": str(int(time.time()) - age), "user": json.dumps({"id": uid})}
    key = hmac.digest(b"WebAppData", b"fixture", hashlib.sha256)
    value = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    return urlencode(dict(data, hash=hmac.digest(key, value.encode(), hashlib.sha256).hex()))


class JournalTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "registry.sqlite"
        self.registry = ServiceRegistry(self.path)
        self.registry.initialize(1001, -99999)
        self.now = datetime.now(timezone.utc)
        self.warn = AsyncMock()

    def rows(self, **filters):
        return [r for card in report(self.path, filters, timezone.utc)["cards"] for r in card["deliveries"]]

    async def test_parallel_topic_fallbacks_retry_each_delivery_once(self):
        async def dispatch(source, message_id):
            async def send(chat_id, text, **kwargs):
                await asyncio.sleep(0)
                if kwargs.get("message_thread_id"):
                    raise TelegramBadRequest(method=None, message="TOPIC_CLOSED")
                return SimpleNamespace(message_id=message_id)

            tracked = journal.telegram_sender(
                self.registry, send, "sound", 1, "2026-12-27", source, 1, MagicMock(), request_id="example",
            )
            await send_to_service_group(tracked, -99999, "secret", {"id": "sound", "group_thread_id": 12})

        await asyncio.gather(dispatch("manual", 78), dispatch("auto", 79))
        self.assertFalse(self.rows(state="error"))
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual([(e["status"], e["retry"]) for e in reversed(row["events"])],
                             [("queued", None), ("send_retry", 0), ("sent", 1), ("delete_pending", None)])
        due = self.registry.list_due_group_reminder_messages(self.now + timedelta(hours=2))
        self.assertCountEqual([item["message_id"] for item in due], [78, 79])

    async def test_unavailable_journal_never_prevents_telegram_delivery(self):
        for source in ("manual", "auto"):
            for operation in ("enqueue", "set_body"):
                with self.subTest(source=source, operation=operation):
                    result = SimpleNamespace(message_id=78)
                    send = AsyncMock(return_value=result)
                    tracked = journal.telegram_sender(
                        self.registry, send, "sound", 1, "2026-12-27", source, 1, MagicMock(),
                    )
                    with patch.object(journal, operation, side_effect=sqlite3.OperationalError("busy")):
                        self.assertIs(await tracked(-99999, "Example"), result)
                    send.assert_awaited_once()
                    self.assertFalse(self.rows())

    async def test_untrusted_receipt_file_is_not_written_or_read(self):
        path = journal._receipt_file(self.registry)
        path.write_bytes(b"untouched")
        path.chmod(0o644)
        with self.assertRaises(PermissionError):
            journal._defer_send(self.registry, ())
        journal.reconcile_telegram(self.registry)
        self.assertEqual(path.read_bytes(), b"untouched")

    async def test_replay_stops_on_busy_but_isolates_bad_receipts(self):
        send = AsyncMock(side_effect=[SimpleNamespace(message_id=i) for i in (121, 122, 123)])
        tracked = journal.telegram_sender(self.registry, send, "sound", 1, "2026-12-27", "manual",
                                          None, MagicMock())
        with patch.object(journal, "enqueue", side_effect=sqlite3.OperationalError("locked")):
            for _ in range(3):
                await tracked(-99999, "Example")
        restore = journal._restore_send
        with self.registry._connection(notify=False) as db:
            db.execute("BEGIN IMMEDIATE")
            with patch.object(journal, "_restore_send", wraps=restore) as replay:
                journal._replay_sends(self.registry, MagicMock())
                self.assertEqual(replay.call_count, 1)
        self.assertFalse(self.rows())

        def fail_one(db, row):
            if row["mid"] == 122:
                raise sqlite3.IntegrityError("one receipt")
            restore(db, row)

        with patch.object(journal, "_restore_send", side_effect=fail_one):
            journal._replay_sends(self.registry, MagicMock())

        def message_ids():
            with self.registry._connection(notify=False) as db:
                return [row[0] for row in db.execute("SELECT message_id FROM reminder_journal")]

        self.assertCountEqual(message_ids(), ["121", "123"])
        journal._replay_sends(self.registry, MagicMock())
        journal._replay_sends(self.registry, MagicMock())
        self.assertCountEqual(message_ids(), ["121", "122", "123"])
        self.assertEqual(send.await_count, 3)

    async def test_no_ttl_receipt_replays_after_restart_without_second_send(self):
        send = AsyncMock(return_value=SimpleNamespace(message_id=126))
        tracked = journal.telegram_sender(self.registry, send, "sound", 1, "2026-12-27", "manual",
                                          None, MagicMock(), request_id="once")
        with patch.object(journal, "enqueue", side_effect=sqlite3.OperationalError("locked")):
            await tracked(-99999, "<b>Example</b>", parse_mode="HTML")
            self.assertFalse(self.rows())
        self.registry = ServiceRegistry(self.path)
        self.registry.initialize(1001, -99999)
        journal.recover_interrupted(self.registry)
        journal.reconcile_telegram(self.registry)
        row, = self.rows()
        self.assertEqual(row["status"], "sent")
        self.assertEqual(message_body(self.path, row["id"])["body"], "Example")
        self.assertEqual(journal._receipt_file(self.registry).stat().st_mode & 0o077, 0)
        send.assert_awaited_once()

    async def _lock_after_enqueue(self, *, ttl=None):
        with self.registry._connection(notify=False) as blocker:
            async def accept(chat_id, text, **kwargs):
                blocker.execute("BEGIN IMMEDIATE")
                return SimpleNamespace(message_id=128)

            send = AsyncMock(side_effect=accept)
            tracked = journal.telegram_sender(self.registry, send, "sound", 1, "2026-12-27", "manual",
                                              ttl, MagicMock(), request_id="once")
            await tracked(-99999, "<b>Example</b>", parse_mode="HTML")
            self.assertFalse(blocker.execute("SELECT 1 FROM telegram_pending_receipts").fetchone())
            delivery, key = blocker.execute("SELECT id,delivery_key FROM reminder_journal").fetchone()
        self.assertIn(delivery, self.registry.pending_telegram_receipts)
        with closing(sqlite3.connect(journal._receipt_file(self.registry))) as spool:
            self.assertEqual(spool.execute("SELECT key,mid,body FROM receipts").fetchall(), [(key, 128, "Example")])
        send.assert_awaited_once()
        return delivery, journal.stamp(tracked.accepted_at)

    async def test_lock_after_enqueue_restores_same_delivery_before_interruption_check(self):
        delivery, sent = await self._lock_after_enqueue()
        self.registry = ServiceRegistry(self.path)
        self.registry.initialize(1001, -99999)
        with patch.object(journal, "_accept", side_effect=sqlite3.OperationalError("locked")):
            journal.recover_interrupted(self.registry)
        queued, = self.rows()
        self.assertEqual(queued["status"], "queued")
        journal.recover_interrupted(self.registry)
        journal.recover_interrupted(self.registry)
        row, = self.rows()
        self.assertEqual((row["id"], row["status"], row["sent_at"]), (delivery, "sent", sent))
        self.assertEqual([event["status"] for event in row["events"]], ["sent", "queued"])
        self.assertEqual(message_body(self.path, delivery)["body"], "Example")

    async def test_lock_after_enqueue_replays_only_once_with_in_memory_receipt(self):
        delivery, sent = await self._lock_after_enqueue(ttl=1)
        journal.reconcile_telegram(self.registry)
        journal.reconcile_telegram(self.registry)
        self.assertFalse(self.registry.pending_telegram_receipts)
        row, = self.rows()
        self.assertEqual((row["id"], row["sent_at"]), (delivery, sent))
        self.assertEqual([event["status"] for event in row["events"]], ["delete_pending", "sent", "queued"])
        due, = self.registry.list_due_group_reminder_messages(self.now + timedelta(hours=2))
        self.assertEqual(due["message_id"], 128)

    async def test_spool_locked_during_restart_repairs_provisional_interruption(self):
        delivery, sent = await self._lock_after_enqueue()
        self.registry = ServiceRegistry(self.path)
        self.registry.initialize(1001, -99999)
        with closing(sqlite3.connect(journal._receipt_file(self.registry))) as spool:
            spool.execute("BEGIN EXCLUSIVE")
            journal.recover_interrupted(self.registry)
        journal.reconcile_telegram(self.registry)
        row, = self.rows()
        self.assertEqual((row["id"], row["status"], row["sent_at"]), (delivery, "sent", sent))
        self.assertEqual([event["status"] for event in row["events"]], ["sent", "queued"])

    async def test_accepted_in_memory_receipt_precedes_delayed_spool_replay(self):
        delivery, sent = await self._lock_after_enqueue()
        journal.flush_telegram_receipts(self.registry)
        journal.reconcile_telegram(self.registry)
        row, = self.rows()
        self.assertEqual((row["id"], row["sent_at"]), (delivery, sent))
        self.assertEqual([event["status"] for event in row["events"]], ["sent", "queued"])
        with closing(sqlite3.connect(journal._receipt_file(self.registry))) as spool:
            self.assertFalse(spool.execute("SELECT 1 FROM receipts").fetchone())

    async def test_deferred_edit_survives_acceptance_from_memory_and_repeated_replay(self):
        delivery, sent = await self._lock_after_enqueue(ttl=1)
        edited = datetime.fromisoformat(sent) + timedelta(seconds=1)
        journal.update_deferred_send(self.registry, (-99999, 128), "<b>Updated</b>", edited)
        with patch.object(journal, "_restore_send", side_effect=sqlite3.OperationalError("locked")):
            journal.reconcile_telegram(self.registry)
        self.assertEqual(message_body(self.path, delivery)["body"], "Example")
        # A crash after the journal commit but before the spool commit must be harmless.
        with closing(sqlite3.connect(journal._receipt_file(self.registry))) as spool, spool:
            spool.execute("CREATE TRIGGER keep BEFORE DELETE ON receipts BEGIN SELECT RAISE(IGNORE); END")
            journal.reconcile_telegram(self.registry)
            spool.execute("DROP TRIGGER keep")
        journal.reconcile_telegram(self.registry)
        receipt = message_body(self.path, delivery)
        self.assertEqual(receipt["body"], "Updated")
        self.assertEqual(receipt["body_until"], journal.stamp(datetime.fromisoformat(sent) + timedelta(days=7)))
        row, = self.rows()
        self.assertEqual([e["at"] for e in row["events"] if e["status"] == "edited"], [journal.stamp(edited)])

    async def test_spool_replay_preserves_new_body_while_history_is_pending(self):
        from bot.reminder_edits import _reconcile_journal_edits, _save_edit_without_queue

        delivery, sent = await self._lock_after_enqueue()
        earlier = datetime.fromisoformat(sent) + timedelta(seconds=1)
        later = earlier + timedelta(seconds=1)
        key = (-99999, 128)
        journal.update_deferred_send(self.registry, key, "Earlier", earlier)
        journal.flush_telegram_receipts(self.registry)
        with self.registry._connection(notify=False) as db:
            _save_edit_without_queue(db, key, "Later", later)
            db.execute("""CREATE TRIGGER delay_history BEFORE INSERT ON reminder_journal_events
                          WHEN NEW.status='edited' BEGIN SELECT RAISE(ABORT, 'busy'); END""")
        _reconcile_journal_edits(self.registry, MagicMock())
        with self.registry._connection(notify=False) as db:
            db.execute("DROP TRIGGER delay_history")
            self.assertEqual(tuple(db.execute(
                "SELECT body,edit_event_due FROM reminder_journal WHERE id=?", (delivery,)
            ).fetchone()), ("Later", journal.stamp(later)))
        journal.reconcile_telegram(self.registry)
        _reconcile_journal_edits(self.registry, MagicMock())
        self.assertEqual(message_body(self.path, delivery)["body"], "Later")
        row, = self.rows()
        self.assertCountEqual([e["at"] for e in row["events"] if e["status"] == "edited"],
                              [journal.stamp(earlier), journal.stamp(later)])

    async def _recover_overlapping_edits(self, *, fallback, same_edit=False, same_second=False):
        from bot.reminder_edits import _queue_journal_edit, _reconcile_journal_edits, _save_edit_without_queue

        delivery, sent = await self._lock_after_enqueue()
        first = datetime.fromisoformat(sent) + timedelta(seconds=1)
        last = first if same_edit or same_second else first + timedelta(seconds=1)
        key = (-99999, 128)
        journal.flush_telegram_receipts(self.registry)
        with self.registry._connection(notify=False) as db:
            save = _save_edit_without_queue if fallback else _queue_journal_edit
            save(db, key, "Final" if same_edit else "Previous", first)
        journal.update_deferred_send(self.registry, key, "Final", last)
        journal.reconcile_telegram(self.registry)
        _reconcile_journal_edits(self.registry, MagicMock())
        self.assertEqual(message_body(self.path, delivery)["body"], "Previous" if same_second else "Final")
        row, = self.rows()
        self.assertCountEqual([e["at"] for e in row["events"] if e["status"] == "edited"],
                              [journal.stamp(first)] if same_edit else [journal.stamp(first), journal.stamp(last)])

    async def test_different_edits_in_same_second_keep_both_events_and_primary_text(self):
        await self._recover_overlapping_edits(fallback=True, same_second=True)

    async def test_new_spool_edit_survives_older_queued_edit(self):
        await self._recover_overlapping_edits(fallback=False)

    async def test_new_spool_edit_survives_older_fallback(self):
        await self._recover_overlapping_edits(fallback=True)

    async def test_identical_spool_and_fallback_edit_logged_once(self):
        await self._recover_overlapping_edits(fallback=True, same_edit=True)

    async def test_fallback_retry_after_spool_commit_does_not_duplicate_history(self):
        from bot.reminder_edits import _reconcile_journal_edits, _save_edit_without_queue

        delivery, sent = await self._lock_after_enqueue()
        edited = datetime.fromisoformat(sent) + timedelta(seconds=1)
        key = (-99999, 128)
        journal.flush_telegram_receipts(self.registry)
        journal.update_deferred_send(self.registry, key, "Final", edited)
        journal.reconcile_telegram(self.registry)
        with self.registry._connection(notify=False) as db:
            _save_edit_without_queue(db, key, "Final", edited)
        _reconcile_journal_edits(self.registry, MagicMock())
        self.assertEqual(message_body(self.path, delivery)["body"], "Final")
        row, = self.rows()
        self.assertEqual([e["at"] for e in row["events"] if e["status"] == "edited"], [journal.stamp(edited)])

    async def test_matching_receipt_preserves_history_before_next_queued_edit(self):
        from bot.reminder_edits import _queue_journal_edit, _reconcile_journal_edits, _save_edit_without_queue

        delivery, sent = await self._lock_after_enqueue()
        first = datetime.fromisoformat(sent) + timedelta(seconds=1)
        last = first + timedelta(seconds=1)
        key = (-99999, 128)
        journal.flush_telegram_receipts(self.registry)
        journal.update_deferred_send(self.registry, key, "First", first)
        with self.registry._connection(notify=False) as db:
            _save_edit_without_queue(db, key, "First", first)
        journal.reconcile_telegram(self.registry)
        with self.registry._connection(notify=False) as db:
            _queue_journal_edit(db, key, "Second", last)
        _reconcile_journal_edits(self.registry, MagicMock())
        self.assertEqual(message_body(self.path, delivery)["body"], "Second")
        row, = self.rows()
        self.assertCountEqual([e["at"] for e in row["events"] if e["status"] == "edited"],
                              [journal.stamp(first), journal.stamp(last)])

    async def test_deferred_receipt_limits_preview_without_replay(self):
        delivery, sent = await self._lock_after_enqueue()
        deadline = datetime.fromisoformat(sent) + timedelta(days=7)
        with self.registry._connection(notify=False) as db:
            unsent = journal.enqueue(db, "sound", 1, None, "telegram", "manual", None, key="preview")
            journal.set_body(db, unsent, "Preview")
        with patch("bot.report_server.datetime", wraps=datetime) as clock:
            clock.now.return_value = deadline - timedelta(seconds=1)
            before = message_body(self.path, delivery)
            self.assertEqual((before["sent_at"], before["body_until"], before["body"]),
                             (sent, journal.stamp(deadline), "Example"))
            clock.now.return_value = deadline
            self.assertEqual(message_body(self.path, unsent)["body"], "Preview")
            after = message_body(self.path, delivery)
            self.assertTrue(after["expired"])
            self.assertIsNone(after["body"])
        with self.registry._connection(notify=False) as db:
            self.assertEqual(tuple(db.execute("SELECT status,body FROM reminder_journal WHERE id=?",
                                              (delivery,)).fetchone()), ("queued", "Example"))

    async def test_expired_deferred_edit_never_restores_body_after_failed_replay(self):
        delivery, sent = await self._lock_after_enqueue()
        deadline = datetime.fromisoformat(sent) + timedelta(days=7)
        journal.update_deferred_send(self.registry, (-99999, 128), "Updated", deadline - timedelta(days=6))
        self.registry = ServiceRegistry(self.path)  # Restart without the in-memory receipt.
        with patch.object(journal, "_restore_send", side_effect=sqlite3.OperationalError("locked")):
            journal.prune_bodies(self.registry, deadline)
        with self.registry._connection(notify=False) as db:
            self.assertIsNone(db.execute("SELECT body FROM reminder_journal WHERE id=?", (delivery,)).fetchone()[0])
        journal.reconcile_telegram(self.registry)
        row, = self.rows()
        self.assertEqual([e["status"] for e in row["events"]], ["edited", "sent", "queued"])
        self.assertIsNone(message_body(self.path, delivery)["body"])

    async def test_deferred_receipt_cannot_overwrite_a_newer_confirmed_edit(self):
        delivery, sent = await self._lock_after_enqueue()
        first = datetime.fromisoformat(sent) + timedelta(seconds=1)
        journal.update_deferred_send(self.registry, (-99999, 128), "Earlier", first)
        journal.flush_telegram_receipts(self.registry)
        with self.registry._connection(notify=False) as db:
            journal.edited_telegram(db, (-99999, 128), "Latest", first + timedelta(seconds=1))
        journal.reconcile_telegram(self.registry)
        self.assertEqual(message_body(self.path, delivery)["body"], "Latest")
        row, = self.rows()
        self.assertEqual([e["at"] for e in row["events"] if e["status"] == "edited"],
                         [journal.stamp(first + timedelta(seconds=1)), journal.stamp(first)])

    async def test_report_refuses_an_unsafe_deferred_receipt(self):
        delivery, _ = await self._lock_after_enqueue()
        journal._receipt_file(self.registry).chmod(0o644)
        with self.assertRaises(PermissionError):
            message_body(self.path, delivery)

    async def test_deferred_send_preserves_independent_expiry_history(self):
        send = AsyncMock(return_value=SimpleNamespace(message_id=127))
        tracked = journal.telegram_sender(self.registry, send, "sound", 1, "2026-12-27", "manual",
                                          1, MagicMock())
        with patch.object(journal, "set_body", side_effect=sqlite3.OperationalError("locked")):
            await tracked(-99999, "Example")
        self.registry.record_group_reminder_messages("sound", 1, "2026-12-27", ((-99999, 127),), 1)
        expiry, = self.registry.list_due_group_reminder_messages(self.now + timedelta(hours=2))
        self.registry.complete_group_reminder_message_deletion(expiry["id"])
        journal.reconcile_telegram(self.registry)
        row, = self.rows()
        self.assertEqual(row["status"], "deleted")
        self.assertEqual(message_body(self.path, row["id"])["body"], "Example")
        self.assertFalse(self.registry.list_due_group_reminder_messages(self.now + timedelta(hours=2)))
        send.assert_awaited_once()

    async def test_failed_error_log_preserves_api_exception_and_general_topic_fallback(self):
        closed = TelegramBadRequest(method=None, message="TOPIC_CLOSED")
        result = SimpleNamespace(message_id=89)
        send = AsyncMock(side_effect=[closed, result])
        tracked = journal.telegram_sender(self.registry, send, "sound", 1, "2026-12-27", "auto", 1, MagicMock())
        with patch.object(journal, "failed", side_effect=sqlite3.OperationalError("busy")):
            response = await send_to_service_group(tracked, -99999, "Example", {"id": "sound", "group_thread_id": 12})
        self.assertIs(response, result)
        self.assertEqual(send.await_count, 2)
        row, = self.rows()
        self.assertEqual(row["status"], "delete_pending")
        self.assertIn("send_retry", [event["status"] for event in row["events"]])
        send.side_effect = closed
        with patch.object(journal, "failed", side_effect=sqlite3.OperationalError("busy")):
            with self.assertRaises(TelegramBadRequest) as raised:
                await tracked(-99999, "Other")
        self.assertIs(raised.exception, closed)
        self.assertEqual(len(self.registry.pending_telegram_failures), 1)
        journal.reconcile_telegram(self.registry)
        self.assertFalse(self.registry.pending_telegram_failures)
        self.assertEqual(message_body(self.path, row["id"])["body"], "Example")
        journal.prune_bodies(self.registry, self.now + timedelta(days=8))
        with self.registry._connection(notify=False) as db:
            self.assertFalse(db.execute("SELECT 1 FROM reminder_journal WHERE body IS NOT NULL").fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM reminder_journal WHERE status='send_failed'").fetchone()[0], 1)

    async def test_topic_fallback_failure_is_one_terminal_error(self):
        send = AsyncMock(side_effect=[
            TelegramBadRequest(method=None, message="message thread not found"), OSError("secret"),
        ])
        tracked = journal.telegram_sender(
            self.registry, send, "sound", 1, "2026-12-27", "manual", None, MagicMock(),
        )
        with self.assertRaises(OSError):
            await send_to_service_group(tracked, -99999, "secret", {"id": "sound", "group_thread_id": 12})
        row, = self.rows()
        self.assertEqual(row["status"], "send_failed")
        self.assertEqual(row["reason"], "OSError")
        self.assertEqual([e["status"] for e in reversed(row["events"])], ["queued", "send_retry", "send_failed"])
        self.assertNotIn("secret", str(row))

    async def test_telegram_atomic_delete_queue_and_history(self):
        tracked = journal.telegram_sender(
            self.registry, AsyncMock(return_value=SimpleNamespace(message_id=78)),
            "sound", 1, "2026-12-27", "manual", 1, MagicMock(),
        )
        await tracked(-99999, "secret")
        self.assertFalse(self.registry.list_due_group_reminder_messages(self.now))
        due = self.now + timedelta(hours=2)
        item, = self.registry.list_due_group_reminder_messages(due)
        self.registry.record_group_reminder_message_delete_error(item["id"], "secret", due)
        self.registry.complete_group_reminder_message_deletion(item["id"], missing=True)
        self.assertFalse(self.registry.list_due_group_reminder_messages(due + timedelta(days=1)))
        row, = self.rows(state="missing")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual([x["status"] for x in reversed(row["events"])],
                         ["queued", "sent", "delete_pending", "delete_retry", "missing"])
        self.assertNotIn("secret", str(row))

    async def test_history_failure_keeps_receipt_and_does_not_repeat_send_on_restart(self):
        send = AsyncMock(return_value=SimpleNamespace(message_id=72))
        tracked = journal.telegram_sender(self.registry, send, "sound", 1, "2026-12-27", "manual", 2, MagicMock())
        with self.registry._connection(notify=False) as db:
            db.execute("""CREATE TRIGGER reject_sent BEFORE INSERT ON reminder_journal_events
                          WHEN NEW.status='sent' BEGIN SELECT RAISE(ABORT,'history unavailable'); END""")
        await tracked(-99999, "Example")
        row, = self.rows()
        self.assertEqual(row["status"], "delete_pending")
        self.registry.record_group_reminder_messages("sound", 1, "2026-12-27", ((-99999, 72),), 2)
        with self.registry._connection(notify=False) as db:
            db.execute("DROP TRIGGER reject_sent")
        self.registry = ServiceRegistry(self.path)
        self.registry.initialize(1001, -99999)
        journal.recover_interrupted(self.registry)
        journal.recover_interrupted(self.registry)
        repaired, = self.rows()
        self.assertEqual(row["id"], repaired["id"])
        self.assertEqual([e["status"] for e in repaired["events"]], ["delete_pending", "sent", "queued"])
        receipt = message_body(self.path, row["id"])
        self.assertEqual(datetime.fromisoformat(receipt["body_until"]) -
                         datetime.fromisoformat(receipt["sent_at"]), timedelta(days=7))
        send.assert_awaited_once()

    async def test_retry_accepted_metadata_merges_expiry_capture(self):
        send = AsyncMock(return_value=SimpleNamespace(message_id=75))
        tracked = journal.telegram_sender(self.registry, send, "sound", 1, "2026-12-27", "manual", 2, MagicMock())
        with patch.object(journal, "_accept", side_effect=sqlite3.OperationalError("busy")):
            await tracked(-99999, "Example")
        initial, = self.rows()
        self.registry.record_group_reminder_messages("sound", 1, "2026-12-27", ((-99999, 75),), 2)
        self.registry = ServiceRegistry(self.path)
        self.registry.initialize(1001, -99999)
        journal.recover_interrupted(self.registry)
        row, = self.rows()
        self.assertEqual(row["id"], initial["id"])
        self.assertEqual(row["status"], "delete_pending")
        self.assertFalse(self.registry.pending_telegram_receipts)
        self.assertEqual(len(self.registry.list_due_group_reminder_messages(self.now + timedelta(hours=3))), 1)
        send.assert_awaited_once()

    async def test_restart_recovers_only_captured_telegram_parts_after_both_writes_fail(self):
        day = "2026-12-27"
        send = AsyncMock(side_effect=[SimpleNamespace(message_id=mid) for mid in (101, 102)])
        tracked = journal.telegram_sender(self.registry, send, "sound", 1, day, "manual", 2, MagicMock())
        with patch.object(journal, "_accept", side_effect=sqlite3.OperationalError("busy")) as accept:
            await tracked(-99999, "First part")
            await tracked(-99999, "Second part")
            receipts = dict(self.registry.pending_telegram_receipts)
            self.registry.capture_group_reminder_messages("sound", 1, day, ((-99999, 102), (-99999, 101)), 2)
            self.assertEqual(accept.call_count, 4)
        with self.registry._connection(notify=False) as db:
            unknown = journal.enqueue(db, "sound", 1, day, "telegram", "manual", 2)

        self.registry = ServiceRegistry(self.path)
        self.registry.initialize(1001, -99999)
        journal.recover_interrupted(self.registry)
        journal.recover_interrupted(self.registry)
        rows = {row["id"]: row for row in self.rows()}
        self.assertEqual(set(rows), {*receipts, unknown})
        self.assertEqual(rows[unknown]["reason"], "interrupted")
        for delivery, (_, mid, sent_at) in receipts.items():
            row = rows[delivery]
            self.assertEqual(row["status"], "delete_pending")
            self.assertEqual(row["sent_at"], journal.stamp(sent_at))
            self.assertEqual([e["status"] for e in row["events"]], ["delete_pending", "sent", "queued"])
            body = message_body(self.path, delivery)
            self.assertEqual(body["body"], "First part" if mid == 101 else "Second part")
            self.assertEqual(body["body_until"], journal.stamp(sent_at + timedelta(days=7)))
            with self.registry._connection(notify=False) as db:
                self.assertEqual(db.execute("SELECT message_id FROM reminder_journal WHERE id=?",
                                            (delivery,)).fetchone()[0], str(mid))
        capture, = self.registry.list_group_reminder_expiry_captures()
        self.registry.record_group_reminder_messages(
            "sound", 1, day, capture["message_refs"], 2, sent_at=capture["sent_at"],
        )
        self.assertFalse(self.registry.list_group_reminder_expiry_captures())
        due = self.registry.list_due_group_reminder_messages(self.now + timedelta(hours=3))
        self.assertCountEqual([row["message_id"] for row in due], [101, 102])
        self.assertEqual(send.await_count, 2)

    async def test_telegram_capture_survives_failed_recovery_and_independent_deletion(self):
        day = "2026-12-27"
        reminder = self.registry.add_group_reminder(1001, "sound", 2, "11:54", allow_duplicate=True)
        send = AsyncMock(return_value=SimpleNamespace(message_id=103))
        tracked = journal.telegram_sender(self.registry, send, "sound", reminder, day, "auto", 2, MagicMock())
        with patch.object(journal, "_accept", side_effect=sqlite3.OperationalError("busy")):
            await tracked(-99999, "Example")
            initial, = self.rows()
            self.registry.mark_group_reminder_delivered(
                reminder, day, "group", message_refs=((-99999, 103),), ttl_hours=2,
            )
            self.registry = ServiceRegistry(self.path)
            self.registry.initialize(1001, -99999)
            journal.recover_interrupted(self.registry)
            queued, = self.rows()
            self.assertEqual(queued["status"], "queued")
            capture, = self.registry.list_group_reminder_expiry_captures()
            self.registry.record_group_reminder_messages(
                "sound", reminder, day, capture["message_refs"], 2, sent_at=capture["sent_at"],
            )
            expiry, = self.registry.list_due_group_reminder_messages(self.now + timedelta(hours=3))
            self.registry.complete_group_reminder_message_deletion(expiry["id"])
        self.registry = ServiceRegistry(self.path)
        self.registry.initialize(1001, -99999)
        journal.recover_interrupted(self.registry)
        repaired, = self.rows()
        self.assertEqual(repaired["id"], initial["id"])
        self.assertEqual(repaired["status"], "deleted")
        self.assertCountEqual([e["status"] for e in repaired["events"]],
                              ["queued", "sent", "delete_pending", "deleted"])
        self.assertFalse(self.registry.list_due_group_reminder_messages(self.now + timedelta(hours=3)))
        with self.registry._connection(notify=False) as db:
            self.assertFalse(db.execute("SELECT * FROM telegram_pending_receipts").fetchall())
        send.assert_awaited_once()

    async def test_manual_telegram_without_expiry_recovers_before_any_capture(self):
        send = AsyncMock(return_value=SimpleNamespace(message_id=106))
        tracked = journal.telegram_sender(self.registry, send, "sound", 1, "2026-12-27", "manual", None, MagicMock())
        with patch.object(journal, "_accept", side_effect=sqlite3.OperationalError("busy")):
            await tracked(-99999, "Example")
        self.registry = ServiceRegistry(self.path)
        self.registry.initialize(1001, -99999)
        journal.recover_interrupted(self.registry)
        row, = self.rows()
        self.assertEqual(row["status"], "sent")
        self.assertEqual([e["status"] for e in row["events"]], ["sent", "queued"])
        send.assert_awaited_once()

    async def test_telegram_delivery_marker_recovers_receipt_without_expiry(self):
        day = "2026-12-27"
        reminder = self.registry.add_group_reminder(1001, "sound", 2, "11:54", allow_duplicate=True)
        send = AsyncMock(return_value=SimpleNamespace(message_id=105))
        tracked = journal.telegram_sender(self.registry, send, "sound", reminder, day, "auto", None, MagicMock())
        with patch.object(journal, "_accept", side_effect=sqlite3.OperationalError("busy")):
            await tracked(-99999, "Example")
            self.registry.mark_group_reminder_delivered(reminder, day, "group", message_refs=((-99999, 105),))
        self.registry = ServiceRegistry(self.path)
        self.registry.initialize(1001, -99999)
        journal.recover_interrupted(self.registry)
        row, = self.rows()
        self.assertEqual(row["status"], "sent")
        self.assertEqual([e["status"] for e in row["events"]], ["sent", "queued"])
        self.assertFalse(self.registry.list_group_reminder_expiry_captures())
        self.assertFalse(self.registry.list_due_group_reminder_messages(self.now + timedelta(days=7)))
        send.assert_awaited_once()

    async def test_receipt_capture_error_does_not_block_independent_telegram_expiry(self):
        day = "2026-12-27"
        send = AsyncMock(return_value=SimpleNamespace(message_id=104))
        tracked = journal.telegram_sender(self.registry, send, "sound", 1, day, "manual", 2, MagicMock())
        with self.registry._connection(notify=False) as db:
            db.execute("""CREATE TRIGGER reject_receipt BEFORE INSERT ON telegram_pending_receipts
                          BEGIN SELECT RAISE(ABORT,'capture unavailable'); END""")
        with patch.object(journal, "_accept", side_effect=sqlite3.OperationalError("busy")):
            await tracked(-99999, "Example")
            with self.assertLogs("bot.service_registry", level="WARNING"):
                self.registry.capture_group_reminder_messages("sound", 1, day, ((-99999, 104),), 2)
                capture, = self.registry.list_group_reminder_expiry_captures()
                self.registry.record_group_reminder_messages(
                    "sound", 1, day, capture["message_refs"], 2, sent_at=capture["sent_at"],
                )
        due, = self.registry.list_due_group_reminder_messages(self.now + timedelta(hours=3))
        self.assertEqual(due["message_id"], 104)
        journal.reconcile_telegram(self.registry)
        repaired, = self.rows()
        self.assertEqual(repaired["status"], "delete_pending")
        send.assert_awaited_once()

    async def test_legacy_import_idempotent(self):
        with self.registry._connection(notify=False) as db:
            db.execute("""INSERT INTO group_reminder_message_expirations
                (service_id,reminder_id,event_date,chat_id,message_id,delete_at)
                VALUES ('sound',7,'2026-12-27',-99999,12,?)""", (journal.stamp(),))
        for _ in range(2):
            self.registry.initialize(1001, -99999)
        row, = self.rows()
        self.assertIsNone(row["sent_at"])
        self.assertEqual(row["source"], "legacy")
        self.assertEqual(len(row["events"]), 1)

    async def test_telegram_failure_no_sensitive_data(self):
        tracked = journal.telegram_sender(self.registry, AsyncMock(side_effect=OSError("secret")),
                                          "sound", 1, None, "auto", None, MagicMock())
        with self.assertRaises(OSError):
            await tracked(-99999, "secret")
        row, = self.rows(state="error")
        self.assertEqual(row["reason"], "OSError")
        self.assertNotIn("secret", str(row))

    def seed(self, ttl=1, mid="mid"):
        with self.registry._connection(notify=False) as db:
            delivery = journal.enqueue(db, "sound", 1, "2026-12-27", "max", "manual", ttl)
            journal.sent(db, delivery, -99999, mid, self.now)

    async def test_max_due_retry_and_success(self):
        self.seed()
        self.seed(None, "permanent")
        self.registry.max_client = AsyncMock()
        delete = self.registry.max_client.delete_message
        delete.side_effect = [MaxHTTPError(429), True]
        for seconds in (0, 3600, 3601, 3660, 3800):
            await journal.expire_max(self.registry, self.now + timedelta(seconds=seconds),
                                     MagicMock(), self.warn)
        self.assertEqual(delete.await_count, 2)
        delete.assert_awaited_with("mid")
        self.warn.assert_not_awaited()
        row, = self.rows(state="deleted")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["events"][1]["reason"], "http_429")
        self.assertEqual(len(self.rows(state="sent")), 1)

    async def test_max_missing_and_denied(self):
        self.registry.max_client = AsyncMock()
        for code, result in [(404, "missing"), (403, "delete_failed")]:
            self.seed(mid=str(code))
            self.registry.max_client.delete_message.side_effect = MaxHTTPError(code)
            await journal.expire_max(self.registry, self.now + timedelta(hours=2),
                                     MagicMock(), self.warn)
            self.assertEqual(self.rows()[0]["status"], result)
        self.warn.assert_awaited_once()

    def test_optional_report_url(self):
        from bot.config import _report_url
        url = "https://bot.example.org/reports/"
        self.assertEqual(_report_url(url), url)
        for value in (None, "", "http://bot.example.org/reports/", "https://u@host/reports/",
                      "https://host:99999/reports/", url + "?token=1", url + "#data", url + "api"):
            self.assertIsNone(_report_url(value))

    async def test_telegram_preview_edit_delete_and_expiry(self):
        async def send(chat_id, text, **kwargs):
            row, = self.rows()
            self.assertEqual(row["status"], "queued")
            self.assertEqual(message_body(self.path, row["id"])["body"], "Звук & свет")
            return SimpleNamespace(message_id=78, text="Звук & свет")

        tracked = journal.telegram_sender(self.registry, send, "sound", 1, "2026-12-27",
                                          "manual", 1, MagicMock())
        await tracked(-99999, "<b>Звук &amp; свет</b>", parse_mode="HTML")
        row, = self.rows()
        delivery = row["id"]
        deadline = datetime.fromisoformat(row["sent_at"]) + timedelta(days=7)
        with self.registry._connection(notify=False) as db:
            journal.edited_telegram(db, (-99999, 78), '<a href="tg://user?id=123">Иван</a>', self.now)
            journal.edited_telegram(db, (-99999, 78), "Иван", self.now)
        self.assertEqual(sum(e["status"] == "edited" for e in self.rows()[0]["events"]), 1)
        due, = self.registry.list_due_group_reminder_messages(self.now + timedelta(hours=2))
        self.registry.complete_group_reminder_message_deletion(due["id"])
        self.assertEqual(message_body(self.path, delivery)["body"], "Иван")
        journal.prune_bodies(self.registry, deadline - timedelta(seconds=1))
        self.assertEqual(message_body(self.path, delivery)["body"], "Иван")
        journal.prune_bodies(self.registry, deadline)
        with self.registry._connection(notify=False) as db:
            self.assertIsNone(db.execute("SELECT body FROM reminder_journal").fetchone()[0])
        self.assertEqual(self.rows()[0]["status"], "deleted")
        self.assertEqual(self.rows()[0]["events"][1]["status"], "edited")

    async def test_protected_body_only_before_expiration(self):
        with self.registry._connection(notify=False) as db:
            delivery = journal.enqueue(db, "sound", 1, None, "max", "manual", None)
            journal.set_body(db, delivery, "PRIVATE")
        url = f"/reports/api/{delivery}/body"
        headers = {"X-Telegram-Init-Data": signed()}
        async with TestClient(TestServer(create_app(self.path, "fixture", 1001, timezone.utc))) as client:
            for raw in ("", signed(45), signed(age=3601)):
                self.assertEqual((await client.post(url, headers={"X-Telegram-Init-Data": raw})).status, 403)
            result = await client.post(url, headers=headers)
            self.assertEqual((await result.json())["body"], "PRIVATE")
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            self.assertNotIn("PRIVATE", await (await client.post("/reports/api", headers=headers)).text())
            with self.registry._connection(notify=False) as db:
                journal.sent(db, delivery, -99999, "mid", self.now - timedelta(days=7))
            result = await (await client.post(url, headers=headers)).json()
            self.assertTrue(result["expired"])
            self.assertIsNone(result["body"])
            self.assertEqual((await client.post("/reports/api/999/body", headers=headers)).status, 404)

    async def test_pending_until_sent_and_recover_telegram_after_restart(self):
        with self.registry._connection(notify=False) as db:
            delivery = journal.enqueue(db, "sound", 1, None, "telegram", "manual", None)
            journal.set_body(db, delivery, "Preview")
        journal.prune_bodies(self.registry, self.now + timedelta(days=9))
        self.assertEqual(message_body(self.path, delivery)["body"], "Preview")
        journal.recover_interrupted(self.registry)
        journal.recover_interrupted(self.registry)
        row, = self.rows()
        self.assertEqual(row["reason"], "interrupted")
        self.assertEqual(len(row["events"]), 2)
        journal.prune_bodies(self.registry, self.now + timedelta(days=9))
        self.assertIsNone(message_body(self.path, delivery)["body"])

    async def test_max_warning_retries_without_repeating_deletion(self):
        self.seed()
        self.registry.max_client = AsyncMock()
        delete = self.registry.max_client.delete_message
        delete.side_effect = MaxHTTPError(403)
        self.warn.side_effect = [False, True]
        for _ in range(3):
            await journal.expire_max(self.registry, self.now + timedelta(hours=2), MagicMock(), self.warn)
            self.registry.max_client = None
        self.assertEqual(self.warn.await_count, 2)
        delete.assert_awaited_once()

    async def test_channel_identity_separates_repeated_manual_sends(self):
        for index, request in enumerate(("first", "second")):
            send = journal.telegram_sender(
                self.registry, AsyncMock(return_value=SimpleNamespace(message_id=index + 1)),
                "sound", 1, "2026-12-27", "manual", None, MagicMock(), request_id=request,
            )
            await send(-99999, "Reminder")
            with self.registry._connection(notify=False) as db:
                journal.enqueue(db, "sound", 1, "2026-12-27", "max", "manual", None, request_id=request)
        with self.registry._connection(notify=False) as db:
            for channel in ("telegram", "max"):
                journal.enqueue(db, "sound", 1, "2026-12-27", channel, "auto", None)
            groups = db.execute("""SELECT count(DISTINCT channel) FROM reminder_journal
                                   GROUP BY dispatch_key""").fetchall()
        self.assertEqual([row[0] for row in groups], [2, 2, 2])

    def test_planned_time_uses_scheduler_digits(self):
        plan = journal.planned_time(self.now.date(), "1８:0０", timezone.utc)
        self.assertEqual(plan, self.now.replace(hour=18, minute=0, second=0, microsecond=0))

    def test_grouped_plan_status_and_shared_body_survive_channel_filters(self):
        plan = self.now.replace(microsecond=0) - timedelta(minutes=10)
        with self.registry._connection(notify=False) as db:
            max_id = journal.enqueue(db, "sound", 1, "2026-12-27", "max", "auto", 1, planned_at=plan)
            tg_id = journal.enqueue(db, "sound", 1, "2026-12-27", "telegram", "auto", 1, planned_at=plan)
            journal.set_body(db, max_id, "MAX copy")
            journal.set_body(db, tg_id, "Общий текст")
            journal.sent(db, tg_id, -99999, 55, self.now)
            journal.sent(db, max_id, -99998, "abc", self.now + timedelta(seconds=2))
            journal.deletion(db, tg_id, "deleted")
            journal.deletion(db, max_id, "delete_retry", reason="http_429")
        result = report(self.path, {"state": "deleted"}, timezone.utc)
        self.assertEqual((result["all_cards"], result["total"], result["accepted"]), (1, 1, 2))
        self.assertEqual(result["counts"]["retry"], 1)
        self.assertEqual(report(self.path, {"state": "retry"}, timezone.utc)["total"], 1)
        card, = result["cards"]
        self.assertEqual(card["planned_at"], journal.stamp(plan))
        self.assertEqual(card["planned_delete_at"], journal.stamp(plan + timedelta(hours=1)))
        self.assertEqual([r["status"] for r in card["deliveries"]], ["delete_retry", "deleted"])
        self.assertNotIn("Общий текст", str(result))
        self.assertEqual(report(self.path, {"channel": "max", "state": "deleted"}, timezone.utc)["total"], 0)
        for channel in ("telegram", "max"):
            filtered, = report(self.path, {"channel": channel}, timezone.utc)["cards"]
            self.assertEqual(len(filtered["deliveries"]), 1)
            self.assertEqual(filtered["status"], "sent")
            self.assertEqual(message_body(self.path, filtered["id"])["body"], "Общий текст")
        with self.registry._connection(notify=False) as db:
            journal.deletion(db, max_id, "missing")
        self.assertEqual(message_body(self.path, tg_id)["status"], "deleted")

    def test_parts_and_pagination_use_whole_cards(self):
        with self.registry._connection(notify=False) as db:
            for i in range(31):
                for part in ("A", "B"):
                    delivery = journal.enqueue(db, "sound", 1, None, "max", "manual", None,
                                               request_id=f"request{i}")
                    journal.set_body(db, delivery, part)
        first = report(self.path, {}, timezone.utc)
        last = report(self.path, {"page": "1"}, timezone.utc)
        self.assertEqual((first["total"], len(first["cards"]), len(last["cards"])), (31, 30, 1))
        cards = first["cards"] + last["cards"]
        self.assertEqual(len({card["id"] for card in cards}), 31)
        self.assertTrue(all(len(card["deliveries"]) == 2 for card in cards))
        self.assertEqual(message_body(self.path, cards[0]["id"])["body"], "A\nB")
        self.assertNotIn("request30", str(first))

    async def test_legacy_max_filter_never_inherits_a_telegram_deletion(self):
        rule = self.registry.add_group_reminder(1001, "sound", 4, "19:00", allow_duplicate=True)
        with self.registry._connection() as db:
            delivery = journal.attach_telegram(db, dict(
                service_id="sound", reminder_id=rule, event_date="2026-12-27", chat_id=-99999,
                message_id=15, delete_at=journal.stamp(self.now), attempts=0,
                next_attempt_at=None, failed_at=None,
            ))
            db.execute("INSERT INTO group_reminder_deliveries VALUES(?,?,?,?)",
                       (rule, "2026-12-27", "max:-9001", journal.stamp(self.now - timedelta(hours=2))))
            journal.deletion(db, delivery, "deleted")
        result = report(self.path, {"channel": "max"}, timezone.utc)
        card, = result["cards"]
        self.assertIn("max", card["legacy_receipts"])
        self.assertNotIn("-9001", str(result))
        self.assertFalse(card["deliveries"])
        self.assertEqual(result["counts"]["deleted"], 0)
        self.assertFalse(report(self.path, {"channel": "max", "state": "deleted"}, timezone.utc)["cards"])
        self.assertEqual(len(self.rows(channel="telegram", state="deleted")), 1)

    async def test_forecast_api_checks_auth_for_list_and_text(self):
        client = TestClient(TestServer(create_app(self.path, "fixture", 1001, timezone.utc)))
        endpoint = "/reports/api/forecast"
        preview = endpoint + "?preview=" + "a" * 32
        async with client:
            for path in (endpoint, preview):
                for raw in ("", signed(45), signed(age=3601)):
                    response = await client.post(path, headers={"X-Telegram-Init-Data": raw})
                    self.assertEqual(response.status, 403)
            headers = {"X-Telegram-Init-Data": signed()}
            response = await client.post(endpoint, headers=headers)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            data = await response.json()
            self.assertIn("cards", data)
            self.assertNotIn("-99999", str(data))
            self.assertEqual((await client.post(preview, headers=headers)).status, 404)
            self.assertEqual((await client.post(endpoint + "?days=90", headers=headers)).status, 400)
            self.assertFalse(self.rows())

    async def test_signed_report(self):
        self.seed()
        client = TestClient(TestServer(create_app(self.path, "fixture", 1001, timezone.utc)))
        async with client:
            for asset in ("", "report.css", "report.js"):
                response = await client.get("/reports/" + asset)
                self.assertEqual(response.status, 200)
                self.assertNotIn("fixture", await response.text())
            self.assertEqual((await client.get("/reports/report_server.py")).status, 404)
            for raw in ("", signed(45), signed(age=3601), signed(age=-90),
                        signed()+"&user=a", signed().replace("1001", "1002")):
                response = await client.post("/reports/api", headers={"X-Telegram-Init-Data": raw})
                self.assertEqual(response.status, 403)
            headers = {"X-Telegram-Init-Data": signed(age=1800)}
            response = await client.post("/reports/api?channel=max&service=sound", headers=headers)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            data = await response.json()
            self.assertEqual(data["counts"]["pending"], 1)
            self.assertNotIn("-99999", str(data))
            self.assertNotIn("message_id", str(data))
            self.assertEqual((await client.post("/reports/api?days=-1", headers=headers)).status, 400)
            self.assertFalse(self.rows(channel="telegram"))

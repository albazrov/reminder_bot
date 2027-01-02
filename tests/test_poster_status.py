"""Approval and release progress with an open Mini App and no real deliveries."""
import asyncio
import os
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from aiogram.exceptions import TelegramBadRequest

from bot.posters import runtime, status
from bot.posters.controls import controls
from bot.posters.options import upgrade
from bot.posters.preview import approve_card
from bot.posters.web import install


class DeliveryStatus(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        root = Path(enter(tempfile.TemporaryDirectory()))
        (root / "yandex").write_text("fixture")
        enter(patch.dict(os.environ, REMINDER_POSTER_ROOT=str(root), CREDENTIALS_DIRECTORY=str(root)))
        enter(patch("bot.report_server.telegram_actor", return_value=2))
        self.registry = Mock()
        self.registry.list_services.return_value = []
        self.registry.service_admin_display_names.return_value = {1:"Анна", 2:"Иван"}
        self.bot = AsyncMock()
        self.app = web.Application()
        self.pub = install(self.app, self.registry, self.bot, "fixture")
        self.time = datetime(2027, 1, 1, 20, 28, 27, tzinfo=runtime.MOSCOW)
        self.clocks = [enter(patch("bot.posters." + module + ".datetime", wraps=datetime))
                       for module in ("runtime", "controls", "delivery", "web", "preview")]
        self.set_time(self.time)
        self.config = upgrade(dict(runtime.DEFAULT, tg=True, cid="-1001", time="19:00", paused=False))
        self.config.update(weeks=1, folders=["/TEST/Служение"])
        self.pub.store(dict(config=self.config, actor=1, revision=0, log=[],
                            anchor=self.time.replace(hour=17).isoformat()), "init", 1)
        self.rows = enter(patch("bot.posters.runtime.schedule", return_value={self.time.date(): "причастие"}))
        enter(patch("bot.posters.runtime.asset_versions", return_value=(1,)))
        self.draw = enter(patch("bot.posters.runtime._render_pair", return_value=(("tg", b"T"), ("slide", b"S"))))
        enter(patch("bot.posters.controls.thumbnail", return_value="img"))
        self.lookups = [enter(patch("bot.posters." + module + ".check_route", return_value="Чат"))
                        for module in ("controls", "delivery")]
        self.disk = AsyncMock()
        self.disk.api.return_value = {"type":"dir"}
        enter(patch("bot.posters.delivery.Disk", return_value=self.disk))

    def set_time(self, at):
        for clock in self.clocks:
            clock.now.return_value = at

    async def open(self):
        info = await controls(self.pub, self.pub.read(), 1, "settings", {})
        return dict(start=info["start"], at=info["at"], stamp=info["stamp"], fingerprint=info["fingerprint"],
                    revision=info["revision"], settingsRevision=info["delivery"]["settingsRevision"])

    async def test_late_approval_from_mini_app(self):
        entered, finish = asyncio.Event(), asyncio.Event()

        async def hold(*args):
            entered.set()
            await finish.wait()
            self.set_time(self.time.replace(second=58))
            return "uploaded and verified"

        self.disk.publish.side_effect = hold
        url = "/reports/posters?action="
        with patch.object(self.pub, "run", new=AsyncMock()):
            async with TestClient(TestServer(self.app)) as client:
                body = await self.open()

                async def post(action, **kw):
                    response = await client.post(url + action, json={**body, **kw})
                    return await response.json()

                async def outcome(operation):
                    while True:
                        result = await post("progress", operation=operation)
                        if result["outcome"] != "running":
                            return result["outcome"]
                        await asyncio.sleep(.01)

                self.pub.store(self.pub.read(), "Фоновая запись")
                self.assertTrue((await post("approve"))["saved"])
                self.assertEqual((await post("delivery"))["phase"], "preparing")
                self.set_time(self.time.replace(second=49))
                task = asyncio.create_task(self.pub.tick(self.time.replace(second=47)))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    seen = self.draw.call_count, [lookup.call_count for lookup in self.lookups]
                    for _ in range(2):
                        running = await asyncio.wait_for(post("delivery"), 1)
                        self.assertEqual(running["phase"], "sending")
                        self.assertEqual(running["items"][0]["time"], "20:28:49")
                        self.assertGreater(running["items"][0]["receiptRevision"], body["revision"])
                        self.assertEqual(running["items"][1]["status"], "sending")
                    self.assertEqual(seen, (self.draw.call_count, [lookup.call_count for lookup in self.lookups]))
                    op = "1" * 32
                    await post("dispatch", command="now", operation=op, confirm=True, skip=False)
                finally:
                    finish.set()
                    await task
                # The manual job acquires the lock only after tick has released it.
                self.assertEqual(await asyncio.wait_for(outcome(op), 3), "done")
                done = await post("delivery")
                self.assertEqual(done["phase"], "done")
                self.assertEqual([x["time"] for x in done["items"]], ["20:28:49", "20:28:58"])
                self.assertEqual(done["author"], "Иван")
                self.assertIn("20:28:27", done["approvedAt"])
                self.assertEqual((await post("delivery"))["phase"], "done")
                self.assertIn("error", await post("now", revision=done["revision"], confirm=True, skip=False))
                await post("dispatch", command="now", operation="2"*32, confirm=True, repeat=True, skip=False)
                self.assertEqual(await asyncio.wait_for(outcome("2"*32), 3), "stale_repeat")
                await self.pub.tick(self.time + timedelta(minutes=16))
                self.bot.send_photo.assert_awaited_once()
                self.disk.publish.assert_awaited_once()

    async def test_private_approval_then_changed_inputs(self):
        now = self.time.replace(hour=18)
        self.set_time(now)
        body = await self.open()
        state = self.pub.read()
        state["preview_card"] = dict(key="key", version=body["fingerprint"], at=body["at"], users=[1])
        self.pub.store(state, "preview")
        self.assertIn("Одобрено", await approve_card(self.pub, 1, "key"))
        live = status.read(self.pub, body, now)
        self.assertEqual((live["author"], live["phase"]), ("Анна", "scheduled"))
        self.rows.return_value = {}
        self.assertTrue(status.read(self.pub, body, now)["changed"])
        self.pub.store(self.pub.read(), "settings", 2, settings=True)
        self.assertTrue(status.read(self.pub, body, now)["changed"])

    async def test_partial_and_unknown(self):
        body = await self.open()
        await controls(self.pub, self.pub.read(), 1, "approve", body)
        self.bot.send_photo.side_effect = [TelegramBadRequest(Mock(), "closed"), asyncio.TimeoutError()]
        await self.pub.tick(self.time)
        self.assertEqual(status.read(self.pub, body, self.time)["phase"], "partial")
        await controls(self.pub, self.pub.read(), 2, "approve", body)
        await self.pub.tick(self.time)
        live = status.read(self.pub, body, self.time)
        self.assertEqual(live["phase"], "unknown")
        self.assertEqual(live["author"], "Анна")
        await self.pub.tick(self.time + timedelta(minutes=20))
        self.assertEqual(self.bot.send_photo.await_count, 2)
        self.disk.publish.assert_awaited_once()

    async def test_resave_and_competing_approval(self):
        body = await self.open()
        await controls(self.pub, self.pub.read(), 1, "configure", body)
        await controls(self.pub, self.pub.read(), 1, "approve", body)
        await controls(self.pub, self.pub.read(), 2, "approve", body)
        live = status.read(self.pub, body, self.time)
        self.assertEqual(live["author"], "Анна")
        self.assertEqual(live["phase"], "preparing")
        self.assertEqual(sum("Выпуск одобрен" in x["text"] for x in live["history"]), 1)
        await self.pub.tick(self.time)
        self.draw.return_value = (("tg", b"T2"), ("slide", b"S2"))
        self.rows.return_value = {self.time.date(): "другая программа"}
        self.assertTrue(status.read(self.pub, body, self.time)["changed"])
        updated = await self.open()
        self.assertEqual(status.read(self.pub, updated, self.time)["phase"], "previous")
        self.bot.send_photo.assert_awaited_once()

    async def test_each_topic_folder_format_and_restart(self):
        state = self.pub.read()
        state["config"].update(routes=[dict(cid="-1001", topic=i) for i in [3, 5]],
                               folders=["/TEST/Первая", "/TEST/Вторая"], formats=1)
        self.pub.store(state, "settings", 2, settings=True)
        body = await self.open()
        await controls(self.pub, self.pub.read(), 2, "approve", body)
        self.disk.publish.side_effect = [None, TimeoutError, None, None, None]
        await self.pub.tick(self.time)
        reopened = runtime.Publisher(self.pub.root, self.registry, self.bot)
        live = status.read(reopened, body, self.time)
        self.assertEqual(live["phase"], "partial")
        self.assertEqual([x["status"] for x in live["items"]], ["done"]*3+["failed", "done", "done"])
        await controls(reopened, reopened.read(), 1, "approve", body)
        await reopened.tick(self.time)
        self.assertEqual(status.read(reopened, body, self.time)["phase"], "done")
        self.assertEqual(self.disk.publish.await_count, 5)
        self.assertEqual(self.disk.publish.await_args_list[1], self.disk.publish.await_args_list[-1])
        self.assertEqual(self.bot.send_photo.await_count, 2)

    async def test_upgrade_preserves_manual_results_and_explicit_keep_schedule(self):
        now = self.time.replace(hour=18)
        self.set_time(now)
        body = await self.open()
        await controls(self.pub, self.pub.read(), 1, "now", dict(body, confirm=True, skip=False))
        state = self.pub.read()
        # Simulate the prior on-disk format, with no receipt timestamps.
        self.assertEqual(status.read(self.pub, body, self.time)["phase"], "approval")
        for key in ("revisions", "times", "versions", "verified", "before_due"):
            state["manual"].pop(key)
        state.pop("receipts", None)
        self.pub.store(state, "reopen")
        live = status.read(self.pub, body, now)
        self.assertEqual(live["phase"], "done")
        self.assertTrue(live["planned"])
        self.assertIsNone(live["items"][0]["time"])
        overdue = status.read(self.pub, body, self.time)
        self.assertTrue(overdue["planned"])
        self.assertTrue(overdue["requiresRepeat"])
        self.assertEqual(overdue["phase"], "approval")
        with self.assertRaisesRegex(ValueError, "повтор"):
            await controls(self.pub, self.pub.read(), 1, "now", dict(body, confirm=True, skip=False))
        self.bot.send_photo.assert_awaited_once()

    async def test_repeat_receipt_after_scheduled_time(self):
        self.set_time(self.time.replace(hour=17))
        state = self.pub.read()
        state["config"]["disk"] = False
        self.pub.store(state, "Telegram only", settings=True)
        body = await self.open()
        await controls(self.pub, self.pub.read(), 1, "now", dict(body, confirm=True, skip=True))
        before = self.pub.read()["revision"]
        self.set_time(self.time.replace(hour=18))
        await controls(self.pub, self.pub.read(), 1, "now", dict(body, confirm=True, repeat=True, skip=False))
        live = status.read(self.pub, body, self.time)
        self.assertEqual(live["phase"], "done")
        for item in live["items"]:
            self.assertGreater(item["receiptRevision"], before)
            self.assertEqual(item["time"], "18:28:27")
        self.assertEqual(self.bot.send_photo.await_count, 2)

    async def test_failed_repeat_over_earlier_success_after_deadline(self):
        await self.check_failed_repeat(skip=False)

    async def test_failed_repeat_with_skip_after_deadline(self):
        await self.check_failed_repeat(skip=True)

    async def check_failed_repeat(self, skip):
        self.set_time(self.time.replace(hour=17))
        state = self.pub.read()
        state["config"].update(disk=False, routes=[dict(cid="-1001", topic=i) for i in [3, 5]])
        self.pub.store(state, "topics", settings=True)
        body = await self.open()
        await controls(self.pub, self.pub.read(), 1, "now", dict(body, confirm=True, skip=True))
        self.bot.send_photo.side_effect = [None, TelegramBadRequest(Mock(), "closed"), None]
        await controls(self.pub, self.pub.read(), 1, "now", dict(body, confirm=True, repeat=True, skip=skip))
        self.set_time(self.time)
        live = status.read(self.pub, body, self.time)
        self.assertEqual(live["phase"], "partial")
        self.assertEqual(live["retryKeys"], ["tg:-1001:5"])
        self.assertTrue((await controls(self.pub, self.pub.read(), 1, "settings", {}))["retry"])
        await controls(self.pub, self.pub.read(), 1, "again", await self.open())
        self.assertEqual([x.kwargs["message_thread_id"] for x in self.bot.send_photo.await_args_list],
                         [3, 5, 3, 5, 5])
        self.assertEqual(status.read(self.pub, body, self.time)["phase"], "done")

    async def test_manual_receipt_without_scheduled_result(self):
        self.set_time(self.time.replace(hour=18))
        body = await self.open()
        await controls(self.pub, self.pub.read(), 1, "now", dict(body, confirm=True, skip=False))
        live = status.read(self.pub, body, self.time)
        self.assertEqual(live["phase"], "approval")
        for item in live["items"]:
            self.assertGreater(item["receiptRevision"], body["revision"])

    async def test_disk_verification_keeps_manual_chat_receipt(self):
        body = await self.open()
        await controls(self.pub, self.pub.read(), 1, "now", dict(body, confirm=True, skip=False))
        # Simulate the original slot, which kept Telegram only in manual.results.
        state = self.pub.read()
        state["deliveries"][body["start"]].pop("tg:-1001:0", None)
        self.pub.store(state, "legacy receipt")
        self.disk.publish.return_value = "already verified"
        self.set_time(self.time.replace(second=56))
        await self.pub.tick(self.time.replace(second=56))
        live = status.read(self.pub, body, self.time)
        self.assertEqual(live["phase"], "done")
        self.assertEqual([x["time"] for x in live["items"]], ["20:28:27", "20:28:56"])
        self.assertTrue(live["items"][1]["verified"])
        with self.assertRaisesRegex(ValueError, "повтор"):
            await controls(self.pub, self.pub.read(), 2, "now", dict(body, confirm=True, skip=False))
        self.bot.send_photo.assert_awaited_once()

    async def test_pause_then_retry_only_rejection(self):
        state = self.pub.read()
        state["config"]["routes"] = [dict(cid="-1001", topic=i) for i in [3, 5, 6]]
        self.pub.store(state, "settings", 2, settings=True)
        body = await self.open()
        await controls(self.pub, self.pub.read(), 1, "approve", body)
        self.bot.send_photo.side_effect = [None, TelegramBadRequest(Mock(), "closed"), asyncio.TimeoutError(), None]
        await self.pub.tick(self.time)
        await controls(self.pub, self.pub.read(), 1, "configure", dict(config=dict(state["config"], paused=True)))
        body = await self.open()
        live = status.read(self.pub, body, self.time)
        self.assertTrue(live["manualRetry"])
        await controls(self.pub, self.pub.read(), 2, "again", body)
        self.assertTrue(self.pub.read()["config"]["paused"])
        self.assertEqual([x.kwargs["message_thread_id"] for x in self.bot.send_photo.await_args_list], [3,5,6,5])
        self.disk.publish.assert_awaited_once()
        live = status.read(self.pub, body, self.time)
        # Pausing changed the configuration fingerprint. Earlier successes retain their version.
        self.assertEqual([x["status"] for x in live["items"]], ["previous","done","unknown","previous"])
        with self.assertRaises(ValueError):
            await controls(self.pub, self.pub.read(), 2, "again", body)

    async def test_manual_overdue_version_survives_programme_change(self):
        body = await self.open()
        await controls(self.pub, self.pub.read(), 1, "now", dict(body, confirm=True, skip=False))
        self.draw.return_value = (("tg", b"T2"), ("slide", b"S2"))
        self.rows.return_value = {self.time.date(): "другая программа"}
        live = status.read(self.pub, await self.open(), self.time)
        self.assertEqual(live["items"][0]["status"], "previous")
        self.assertEqual(live["items"][0]["time"], "20:28:27")
        self.bot.send_photo.assert_awaited_once()

    async def test_pre_deadline_manual_keeps_previous_receipts_and_schedule(self):
        now = self.time.replace(hour=18)
        self.set_time(now)
        await controls(self.pub, self.pub.read(), 1, "now", dict(await self.open(), confirm=True, skip=False))
        self.draw.return_value = (("tg", b"T2"), ("slide", b"S2"))
        self.rows.return_value = {self.time.date(): "другая программа"}
        body = await self.open()
        live = status.read(self.pub, body, now)
        self.assertEqual(live["phase"], "previous")
        self.assertTrue(live["planned"])
        self.assertEqual([x["time"] for x in live["items"]], ["18:28:27"]*2)
        with self.assertRaisesRegex(ValueError, "повтор"):
            await controls(self.pub, self.pub.read(), 2, "now", dict(body, confirm=True, skip=False))
        await controls(self.pub, self.pub.read(), 2, "approve", body)
        self.set_time(self.time)
        await self.pub.tick(self.time)
        self.assertEqual(self.bot.send_photo.await_count, 2)
        self.assertEqual(status.read(self.pub, body, self.time)["phase"], "done")

    async def test_delivery_actor_lost_destination_only(self):
        from bot.posters.recipient import RecipientError
        body = await self.open()
        await controls(self.pub, self.pub.read(), 1, "approve", body)

        def lookup(bot, route, actor, config):
            if actor == 1:
                raise RecipientError("Нет доступа к чату")
            return "Чат"

        for check in self.lookups:
            check.side_effect = lookup
        await controls(self.pub, self.pub.read(), 2, "approve", body)
        self.assertEqual(self.pub.read()["actor"], 2)
        self.assertEqual(status.read(self.pub, body, self.time)["author"], "Анна")
        await self.pub.tick(self.time)
        self.bot.send_photo.assert_awaited_once()

    async def test_old_approval_retains_author_after_access_loss(self):
        body = await self.open()
        await controls(self.pub, self.pub.read(), 1, "approve", body)

        def check(actor, service):
            if actor == 1:
                raise PermissionError

        self.registry.require_active_service_editor.side_effect = check
        await controls(self.pub, self.pub.read(), 2, "approve", body)
        self.assertEqual(self.pub.read()["actor"], 2)
        self.assertEqual(status.read(self.pub, body, self.time)["author"], "Анна")
        await self.pub.tick(self.time)
        self.bot.send_photo.assert_awaited_once()

    async def test_one_scheduled_success_does_not_skip_other_recipient(self):
        now = self.time.replace(hour=18)
        self.set_time(now)
        state = self.pub.read()
        state["config"].update(disk=False, routes=[dict(cid="-1001", topic=i) for i in [3, 5]])
        state["deliveries"] = {"2027-01-10":{"tg:-1001:3":"sent"}}
        self.pub.store(state, "rescheduled", 1, settings=True)
        body = await self.open()
        await controls(self.pub, self.pub.read(), 1, "now", dict(body, confirm=True, repeat=True, skip=False))
        self.assertTrue(status.read(self.pub, body, now)["planned"])
        await controls(self.pub, self.pub.read(), 1, "approve", body)
        self.set_time(self.time)
        await self.pub.tick(self.time)
        self.assertEqual([x.kwargs["message_thread_id"] for x in self.bot.send_photo.await_args_list], [3,5,5])
        self.assertFalse(status.read(self.pub, body, self.time)["planned"])

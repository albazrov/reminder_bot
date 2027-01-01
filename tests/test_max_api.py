import asyncio
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from bot.max_api import MaxAPIError, MaxHTTPError, MaxClient, max_runtime, poll_updates, webhook_app
from bot.service_registry import ServiceRegistry


def mock_max():
    """Simulate the HTTP boundary without opening a socket."""
    session = MagicMock()
    session.request.return_value.__aenter__.return_value = response = MagicMock()
    response.status = 200
    response.json = AsyncMock(return_value={"message": {"body": {"mid": "m"}}})
    return MaxClient("test-token", session), session, response


class MaxWebhookTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.registry = ServiceRegistry(Path(tmp.name) / "registry.sqlite3")
        self.registry.initialize(1001, -10001)
        self.registry.add_service_admin(1001, "sound", 2001)
        self.client, self.session, self.response = mock_max()
        self.logger = logging.getLogger(__name__)
        app = webhook_app(self.registry, self.client, "mock-secret", self.logger)
        self.handle = next(iter(app.router.routes())).handler

    async def command(self, code, *, secret="mock-secret", chat=-9001, kind="chat", admin=True):
        self.response.json.side_effect = [
            {"members": [{"user_id": 41 if admin else 42, "is_bot": False}]},
            {"type": kind, "title": f"Команда {abs(chat)}"},
        ]
        request = make_mocked_request("POST", "/max/webhook", {
            "X-Max-Bot-Api-Secret": secret,
        })
        request.json = AsyncMock(return_value={
            "update_type": "message_created",
            "message": {
                "sender": {"user_id": 41},
                "recipient": {"chat_id": chat, "chat_type": kind},
                "body": {"text": f"/here {code}"},
            },
        })
        return await self.handle(request)

    async def test_polling_requires_no_webhook_and_stops_before_session_close(self):
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def receive(registry, client, key, logger):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        config = SimpleNamespace(max_update_mode="polling", max_bot_token="token", max_ca_file=None)
        with patch("bot.max_api.poll_updates", side_effect=receive), patch(
            "bot.max_api.web.TCPSite",
        ) as listener:
            async with max_runtime(self.registry, config, self.logger):
                await asyncio.wait_for(started.wait(), 1)
            listener.assert_not_called()
        self.assertTrue(stopped.is_set())

    async def test_terminal_update_error_allows_next_binding_on_page(self):
        code = self.registry.issue_max_link_code(2001, "sound")
        updates = [
            {"update_type": "message_created", "message": {
                "sender": {"user_id": 41}, "recipient": {"chat_id": chat, "chat_type": "chat"},
                "body": {"text": f"/here {code}"},
            }}
            for chat in (-9000, -9001)
        ]
        self.client.request = AsyncMock(side_effect=[
            {"updates": updates, "marker": 22},
            {"members": [{"user_id": 41}]}, MaxHTTPError(404),
            {"members": [{"user_id": 41}]}, {"type": "chat", "title": "test"},
            asyncio.CancelledError(),
        ])
        with self.assertRaises(asyncio.CancelledError):
            await poll_updates(self.registry, self.client, "test", self.logger)
        self.assertEqual(self.registry.get_service("sound")["max_chat_id"], -9001)
        self.assertEqual(self.registry.max_poll_marker("test"), 22)

    async def test_poll_retries_before_checkpoint_and_resumes(self):
        code = self.registry.issue_max_link_code(2001, "sound")
        update = {
            "update_type": "message_created",
            "message": {"sender": {"user_id": 41},
                        "recipient": {"chat_id": -9001, "chat_type": "chat"},
                        "body": {"text": f"/here {code}"}},
        }
        page = {"updates": [update], "marker": 22}
        markers = []
        self.registry.save_max_poll_marker("test", 11)

        admin_requests = 0

        async def request(method, path, **kwargs):
            nonlocal admin_requests
            if path == "/updates":
                marker = kwargs["params"]["marker"]
                markers.append(marker)
                if marker == "22":
                    raise asyncio.CancelledError()
                return page
            if path.endswith("/admins"):
                admin_requests += 1
                if admin_requests == 1:
                    raise MaxAPIError("Повтор")
                return {"members": [{"user_id": 41}]}
            return {"type": "chat", "title": "test"}

        with patch.object(self.client, "request", side_effect=request), patch(
            "bot.max_api.asyncio.sleep", new_callable=AsyncMock,
        ) as sleep:
            with self.assertRaises(asyncio.CancelledError):
                await poll_updates(self.registry, self.client, "test", self.logger)
        self.assertEqual(markers, ["11", "22"])
        self.assertEqual(admin_requests, 2)
        sleep.assert_awaited_once_with(1)
        self.assertEqual(self.registry.get_service("sound")["max_chat_id"], -9001)
        self.assertEqual(self.registry.max_poll_marker("test"), 22)
        self.assertIsNone(self.registry.max_poll_marker("another"))

    async def test_group_only_admin_code_and_replay(self):
        with self.assertRaises(PermissionError):
            self.registry.issue_max_link_code(2001, "assembly")
        old_code = self.registry.issue_max_link_code(2001, "sound")
        code = self.registry.issue_max_link_code(2001, "sound")
        with self.assertRaises(web.HTTPForbidden):
            await self.command(code, secret="wrong")
        await self.command(code, kind="channel")
        await self.command(code, kind="dialog")
        await self.command(old_code)
        self.session.request.assert_not_called()
        await self.command(code, admin=False)
        self.assertIsNone(self.registry.get_service("sound")["max_chat_id"])
        await self.command(code)
        self.assertEqual(self.registry.get_service("sound")["max_chat_id"], -9001)
        self.assertTrue(self.registry.get_service("sound")["enabled"])
        await self.command(code)
        self.assertEqual(len(self.registry.pending_max_messages()), 1)
        self.response.json.side_effect = None
        await asyncio.gather(*[self.client.deliver(self.registry, self.logger) for _ in range(2)])
        method, url = self.session.request.call_args.args
        self.assertEqual((method, url), ("POST", "https://platform-api2.max.ru/messages"))
        kwargs = self.session.request.call_args.kwargs
        self.assertEqual(kwargs["headers"], {"Authorization": "test-token"})
        self.assertEqual(kwargs["params"], {"chat_id": "-9001", "disable_link_preview": "true"})
        self.assertIn("Чат назначен для служения", kwargs["json"]["text"])
        self.assertEqual(sum(call.args[0] == "POST" for call in self.session.request.call_args_list), 1)

    async def test_replacement_confirmation_and_unique_chat(self):
        await self.command(self.registry.issue_max_link_code(2001, "sound"))
        other_code = self.registry.issue_max_link_code(1001, "assembly")
        await self.command(other_code)
        self.assertIsNone(self.registry.get_service("assembly")["max_chat_id"])
        self.assertTrue(any("уже назначен другому служению" in (item["parts_json"] or "")
                            for item in self.registry.pending_max_messages()))
        self.assertTrue(self.registry.has_max_link_code(other_code))
        replacement = self.registry.issue_max_link_code(2001, "sound")
        await self.command(replacement, chat=-9002)
        self.assertEqual(self.registry.get_service("sound")["max_chat_id"], -9001)
        pending = self.registry.pending_max_link(2001, "sound")
        with self.assertRaises(ValueError):
            self.registry.issue_max_link_code(2001, "sound")
        self.assertEqual(self.registry.pending_max_link(2001, "sound"), pending)
        with self.assertRaises(ValueError):
            self.registry.confirm_max_link(2001, "sound", "stale")
        self.registry.confirm_max_link(2001, "sound", pending["digest"][:12])
        self.assertEqual(self.registry.get_service("sound")["max_chat_id"], -9002)
        self.assertIsNone(self.registry.pending_max_link(2001, "sound"))
        self.assertEqual([item["chat_id"] for item in self.registry.pending_max_messages()], [-9002])

    async def test_invalid_candidate_does_not_block_issuing_another_code(self):
        await self.command(self.registry.issue_max_link_code(2001, "sound"))
        await self.command(self.registry.issue_max_link_code(2001, "sound"), chat=-9002)
        pending = self.registry.pending_max_link(2001, "sound")
        await self.command(self.registry.issue_max_link_code(1001, "assembly"), chat=-9002)

        with self.assertRaises(ValueError):
            self.registry.confirm_max_link(2001, "sound", pending["digest"][:12])
        self.assertIsNone(self.registry.pending_max_link(2001, "sound"))
        self.assertTrue(self.registry.has_max_link_code(self.registry.issue_max_link_code(2001, "sound")))
        self.assertEqual(self.registry.get_service("sound")["max_chat_id"], -9001)

    async def test_slow_chat_does_not_block_targeted_delivery(self):
        await self.command(self.registry.issue_max_link_code(2001, "sound"))
        await self.command(self.registry.issue_max_link_code(1001, "assembly"), chat=-9002)
        slow_started = asyncio.Event()
        release_slow = asyncio.Event()

        async def send(chat_id, text, *, is_current):
            if chat_id == -9001:
                slow_started.set()
                await release_slow.wait()
            return is_current()

        with patch.object(self.client, "send_message", side_effect=send):
            background = asyncio.create_task(self.client.deliver(self.registry, self.logger))
            try:
                await asyncio.wait_for(slow_started.wait(), timeout=1)
                self.assertTrue(await asyncio.wait_for(
                    self.client.deliver(self.registry, self.logger, service_id="assembly"),
                    timeout=1,
                ))
                self.assertEqual(self.registry.pending_max_messages("assembly"), [])
            finally:
                release_slow.set()
                await background

    async def test_returning_to_previous_chat_reuses_schedule_progress(self):
        from bot.service_registry import MaxSchedulePublication

        await self.command(self.registry.issue_max_link_code(2001, "sound"))
        with self.registry._connection() as connection:
            self.registry._record_max_schedule(
                connection, "sound", "2026-11",
                MaxSchedulePublication(-9001, "version", None, {}, ["one", "two"]),
            )
        schedule = next(
            item for item in self.registry.pending_max_messages()
            if item["event_key"].startswith("schedule:")
        )
        self.registry.advance_max_message(schedule["id"])

        for chat in (-9002, -9001):
            await self.command(self.registry.issue_max_link_code(2001, "sound"), chat=chat)
            pending = self.registry.pending_max_link(2001, "sound")
            self.registry.confirm_max_link(2001, "sound", pending["digest"][:12])
            self.assertFalse(self.registry.max_message_pending(schedule["id"], -9001))

        with self.registry._connection() as connection:
            self.registry._record_max_schedule(
                connection, "sound", "2026-11",
                MaxSchedulePublication(-9001, "version", "version", {}),
            )
        self.assertTrue(self.registry.max_message_pending(schedule["id"], -9001))
        resumed = next(
            item for item in self.registry.pending_max_messages() if item["id"] == schedule["id"]
        )
        self.assertEqual(resumed["next_part"], 1)

    async def test_queue_rechecks_binding_after_rate_limit_wait(self):
        await self.command(self.registry.issue_max_link_code(2001, "sound"))
        await self.command(self.registry.issue_max_link_code(2001, "sound"), chat=-9002)
        pending = self.registry.pending_max_link(2001, "sound")
        self.response.json.side_effect = None
        self.session.request.reset_mock()
        self.client._next_send[-9001] = asyncio.get_running_loop().time() + 60

        async def change_binding(delay):
            self.registry.confirm_max_link(2001, "sound", pending["digest"][:12])
            self.client._next_send.clear()

        with patch("bot.max_api.asyncio.sleep", side_effect=change_binding) as wait:
            await self.client.deliver(self.registry, self.logger)
        wait.assert_awaited_once()
        self.session.request.assert_not_called()
        await self.client.deliver(self.registry, self.logger)
        self.assertEqual(self.session.request.call_args.kwargs["params"], {"chat_id": "-9002", "disable_link_preview": "true"})

    async def test_permanent_rejection_does_not_block_same_chat(self):
        await self.command(self.registry.issue_max_link_code(2001, "sound"))
        self.response.json.side_effect = None
        await self.client.deliver(self.registry, self.logger)
        with self.registry._connection() as connection:
            self.registry._queue_max_message(
                connection, "sound", -9001, "schedule:2026-10:first", ["Прошлый график"],
            )
            self.registry._queue_max_message(
                connection, "sound", -9001, "schedule:2026-11:next", ["Следующий график"],
            )
        self.session.request.reset_mock()
        request = self.session.request.return_value

        def respond(method, url, *, json, **kwargs):
            self.response.status = 200 if json["text"] == "Следующий график" else 400
            return request

        self.session.request.side_effect = respond
        self.assertFalse(await self.client.deliver(self.registry, self.logger))
        self.assertEqual(self.registry.pending_max_messages(), [])
        self.assertTrue(self.registry.max_schedule_delivery_failed("sound", "2026-10", -9001))
        self.assertFalse(self.registry.max_schedule_delivery_failed("sound", "2026-11", -9001))
        self.assertEqual(self.session.request.call_count, 2)
        self.assertEqual(self.session.request.call_args.kwargs["json"]["text"], "Следующий график")
        self.assertTrue(await self.client.deliver(self.registry, self.logger))
        self.assertEqual(self.session.request.call_count, 2)

    async def test_webhook_acknowledges_expected_admin_denial(self):
        code = self.registry.issue_max_link_code(2001, "sound")
        self.response.status = 403
        self.assertEqual((await self.command(code)).status, 200)
        self.assertIsNone(self.registry.get_service("sound")["max_chat_id"])
        self.assertTrue(self.registry.has_max_link_code(code))

        self.response.status = 503
        with self.assertRaises(web.HTTPServiceUnavailable):
            await self.command(code)
        self.response.status = 200
        await self.command(code)
        self.assertEqual(self.registry.get_service("sound")["max_chat_id"], -9001)

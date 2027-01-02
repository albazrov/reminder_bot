import asyncio
import json
import logging
import inspect
import sqlite3
import tempfile
import unittest
from contextlib import asynccontextmanager, closing
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove

from bot import readiness, schedule_plan
from bot.excel_parser import RosterMember, ServiceAssignment, ServiceEvent
from bot.handlers import CONTACT_BACK_TEXT, register, router
from bot.month_summary import month_title, next_month
from bot.navigation import NAV_CANCEL_TEXT, NAV_HINT, NAV_HOME_TEXT
from bot.service_registry import ServiceRegistry
from bot.ui import visible_units


def _confirmation_handler():
    return next(
        item.callback
        for item in reversed(router.callback_query.handlers)
        if item.callback.__name__ == "on_confirm"
    )


class ConfirmationHandlerTest(unittest.TestCase):
    def test_test_notify_offers_selected_service_preview(self):
        async def run():
            context = SimpleNamespace(
                interaction_logger=MagicMock(),
                debug_logger=MagicMock(),
                admin_id=67890,
                group_chat_id=-100,
                service_registry=SimpleNamespace(
                    is_super_admin=lambda actor_id: actor_id == 67890,
                    list_services=MagicMock(
                        return_value=[
                            {
                                "id": "sound",
                                "name": "Звук",
                                "group_chat_id": -200,
                                "enabled": True,
                            }
                        ]
                    ),
                    get_service=MagicMock(
                        return_value={
                            "id": "sound",
                            "name": "Звук",
                            "group_chat_id": -200,
                            "enabled": True,
                        }
                    ),
                ),
                bot=SimpleNamespace(
                    send_message=AsyncMock(), delete_message=AsyncMock()
                ),
                prepare_service_test_previews=AsyncMock(
                    return_value={
                        "sunday_date": date(2026, 10, 11),
                        "group_text": "Звук: {task_assignments}",
                        "personal_messages": [
                            {
                                "task": "Микшер",
                                "name": "Алексей",
                                "telegram_id": "123",
                                "text": "Алексей, проверьте звук",
                            }
                        ],
                        "issues": [],
                    }
                ),
            )
            dispatcher = SimpleNamespace(include_router=MagicMock())
            register(dispatcher, context)
            handler = router.message.handlers[-1].callback
            message = SimpleNamespace(
                from_user=SimpleNamespace(id=67890),
                chat=SimpleNamespace(type="private"),
                answer=AsyncMock(),
            )

            await handler(message)

            selection = message.answer.await_args.kwargs["reply_markup"]
            button = selection.inline_keyboard[0][0]
            self.assertEqual(button.callback_data, "service:test_notify:sound")
            admin_router = dispatcher.include_router.call_args_list[0].args[0]
            service_handler = next(
                item.callback for item in admin_router.callback_query.handlers
                if item.callback.__name__ == "on_service_selected"
            )
            callback = SimpleNamespace(
                data=button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await service_handler(callback)

            self.assertEqual(context.bot.send_message.await_count, 0)
            action_markup = callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            preview_button = next(
                button
                for row in action_markup.inline_keyboard
                for button in row
                if button.callback_data == "test_action:preview:sound"
            )
            test_action = next(
                item.callback
                for item in reversed(router.callback_query.handlers)
                if item.callback.__name__ == "on_test_notify_action"
            )
            preview_callback = SimpleNamespace(
                data=preview_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await test_action(preview_callback)

            context.prepare_service_test_previews.assert_awaited_once_with("sound")
            context.bot.send_message.assert_awaited_once()
            self.assertEqual(
                context.bot.send_message.await_args.args[0], 67890
            )
            self.assertIn("Звук", context.bot.send_message.await_args.args[1])
            self.assertIn("Микшер", context.bot.send_message.await_args.args[1])
            self.assertIn(
                "проверьте звук", context.bot.send_message.await_args.args[1]
            )

        asyncio.run(run())

    def test_test_command_rejects_non_admin_and_non_private_chat(self):
        async def run():
            context = SimpleNamespace(
                interaction_logger=MagicMock(),
                debug_logger=MagicMock(),
                admin_id=67890,
                group_chat_id=-100,
                bot=SimpleNamespace(send_message=AsyncMock()),
                prepare_test_previews=AsyncMock(),
            )
            dispatcher = SimpleNamespace(include_router=MagicMock())
            register(dispatcher, context)
            handler = router.message.handlers[-1].callback

            unauthorized = SimpleNamespace(
                from_user=SimpleNamespace(id=12345),
                chat=SimpleNamespace(type="private"),
                answer=AsyncMock(),
            )
            await handler(unauthorized)
            unauthorized.answer.assert_not_awaited()

            group_chat = SimpleNamespace(
                from_user=SimpleNamespace(id=67890),
                chat=SimpleNamespace(type="group"),
                answer=AsyncMock(),
            )
            await handler(group_chat)
            group_chat.answer.assert_not_awaited()
            context.bot.send_message.assert_not_awaited()

        asyncio.run(run())

    def test_group_test_sends_only_a_marked_message_to_selected_group(self):
        async def run():
            context = SimpleNamespace(
                interaction_logger=MagicMock(),
                debug_logger=MagicMock(),
                admin_id=67890,
                service_registry=SimpleNamespace(
                    is_super_admin=lambda actor_id: actor_id == 67890,
                    list_services=MagicMock(
                        return_value=[
                            {
                                "id": "sound",
                                "name": "Звук",
                                "group_chat_id": -200,
                                "enabled": True,
                            }
                        ]
                    ),
                    get_service=MagicMock(
                        return_value={
                            "id": "sound",
                            "name": "Звук",
                            "group_chat_id": -200,
                            "enabled": True,
                        }
                    ),
                ),
                bot=SimpleNamespace(send_message=AsyncMock()),
                prepare_service_test_previews=AsyncMock(),
            )
            dispatcher = SimpleNamespace(include_router=MagicMock())
            register(dispatcher, context)
            handler = next(
                item.callback
                for item in reversed(router.callback_query.handlers)
                if item.callback.__name__ == "on_test_notify_action"
            )
            callback = SimpleNamespace(
                data="test_action:group:sound",
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await handler(callback)

            context.bot.send_message.assert_awaited_once()
            self.assertEqual(
                context.bot.send_message.await_args.args[0], -200
            )
            self.assertIn(
                "ТЕСТ службы «Звук»",
                context.bot.send_message.await_args.args[1],
            )
            self.assertIn(
                "не запускалась",
                callback.message.answer.await_args.args[0],
            )
            context.prepare_service_test_previews.assert_not_awaited()

            malformed = SimpleNamespace(
                data="test_action:group",
                from_user=SimpleNamespace(id=67890),
                message=callback.message,
                answer=AsyncMock(),
            )
            await handler(malformed)
            malformed.answer.assert_awaited_once()
            self.assertIn("устарела", malformed.answer.await_args.args[0])

        asyncio.run(run())

    def test_confirmation_uses_current_registry_group_after_chat_change(self):
        async def run():
            participant = {
                "name": "Алексей",
                "tg_id": 12345,
                "confirmed": True,
                "group_update_sent": False,
                "group_chat_id": -1001,
            }
            context = SimpleNamespace(
                interaction_logger=MagicMock(),
                debug_logger=MagicMock(),
                admin_id=67890,
                state_cache=SimpleNamespace(
                    state={
                        "sunday_date": "2026-10-11",
                        "group_chat_id": -1002,
                        "participants": {"Ответственный": participant},
                    },
                    save=MagicMock(),
                ),
                service_registry=SimpleNamespace(
                    get_service=MagicMock(
                        return_value={
                            "enabled": True,
                            "group_chat_id": -1002,
                        }
                    )
                ),
                bot=SimpleNamespace(send_message=AsyncMock()),
                group_chat_id=-1001,
            )
            dispatcher = SimpleNamespace(include_router=MagicMock())
            register(dispatcher, context)
            handler = _confirmation_handler()
            callback = SimpleNamespace(
                data="cfm:2026-10-11:Ответственный",
                from_user=SimpleNamespace(id=12345, username="alex"),
                message=None,
                answer=AsyncMock(),
            )

            await handler(callback)

            context.bot.send_message.assert_awaited_once()
            self.assertEqual(
                context.bot.send_message.await_args.args[0], -1002
            )
            self.assertEqual(participant["group_chat_id"], -1002)
            self.assertTrue(participant["group_update_sent"])
            from bot.app import _merge_week_state

            merged = _merge_week_state(
                context.state_cache.state,
                {
                    "sunday_date": "2026-10-11",
                    "group_chat_id": -1002,
                    "participants": {
                        "Ответственный": {
                            "name": "Алексей",
                            "tg_id": 12345,
                        }
                    },
                },
                -1002,
            )
            self.assertTrue(
                merged["participants"]["Ответственный"]["group_update_sent"]
            )
            callback.answer.assert_awaited_once_with(
                "Вы уже подтвердили участие"
            )

        asyncio.run(run())

    def test_failed_group_update_can_be_retried_on_duplicate_callback(self):
        async def run():
            participant = {
                "name": "<Алексей>",
                "tg_id": 12345,
                "confirmed": False,
                "group_update_sent": False,
            }
            context = SimpleNamespace(
                interaction_logger=MagicMock(),
                debug_logger=MagicMock(),
                state_cache=SimpleNamespace(
                    state={
                        "sunday_date": "2026-10-11",
                        "participants": {"Ответственный": participant},
                    },
                    save=MagicMock(),
                ),
                bot=SimpleNamespace(
                    send_message=AsyncMock(
                        side_effect=[RuntimeError("temporary"), object()]
                    )
                ),
                group_chat_id=-100,
            )
            dispatcher = SimpleNamespace(include_router=MagicMock())
            register(dispatcher, context)
            handler = _confirmation_handler()
            callback = SimpleNamespace(
                data="cfm:2026-10-11:Ответственный",
                from_user=SimpleNamespace(id=12345, username="alex"),
                message=None,
                answer=AsyncMock(),
            )

            await handler(callback)
            self.assertTrue(participant["confirmed"])
            self.assertFalse(participant["group_update_sent"])

            await handler(callback)

            self.assertTrue(participant["group_update_sent"])
            self.assertEqual(context.bot.send_message.await_count, 2)
            self.assertEqual(
                context.bot.send_message.await_args.kwargs,
                {"parse_mode": None},
            )
            self.assertIn(
                "Нажмите кнопку повторно",
                callback.answer.await_args_list[0].args[0],
            )

        asyncio.run(run())

    def test_confirmation_uses_currently_configured_group(self):
        async def run():
            participant = {
                "name": "Алексей",
                "tg_id": 12345,
                "confirmed": False,
                "group_update_sent": False,
                "group_chat_id": -1001,
            }
            context = SimpleNamespace(
                interaction_logger=MagicMock(),
                debug_logger=MagicMock(),
                state_cache=SimpleNamespace(
                    state={
                        "sunday_date": "2026-10-11",
                        "group_chat_id": -1002,
                        "participants": {"Ответственный": participant},
                    },
                    save=MagicMock(),
                ),
                service_registry=SimpleNamespace(
                    get_service=MagicMock(
                        return_value={
                            "enabled": True,
                            "group_chat_id": -1002,
                        }
                    )
                ),
                bot=SimpleNamespace(send_message=AsyncMock()),
                group_chat_id=-1002,
            )
            dispatcher = SimpleNamespace(include_router=MagicMock())
            register(dispatcher, context)
            callback = SimpleNamespace(
                data="cfm:2026-10-11:Ответственный",
                from_user=SimpleNamespace(id=12345, username="alex"),
                message=None,
                answer=AsyncMock(),
            )

            await _confirmation_handler()(callback)

            self.assertEqual(
                context.bot.send_message.await_args.args[0], -1002
            )

        asyncio.run(run())

    def test_disabled_assembly_saves_confirmation_without_group_notice(self):
        async def run():
            participant = {
                "name": "Алексей",
                "tg_id": 12345,
                "confirmed": False,
                "group_update_sent": False,
                "group_chat_id": -1001,
            }
            context = SimpleNamespace(
                interaction_logger=MagicMock(),
                debug_logger=MagicMock(),
                state_cache=SimpleNamespace(
                    state={
                        "sunday_date": "2026-10-11",
                        "group_chat_id": -1001,
                        "participants": {"Ответственный": participant},
                    },
                    save=MagicMock(),
                ),
                service_registry=SimpleNamespace(
                    get_service=MagicMock(return_value={"enabled": False})
                ),
                bot=SimpleNamespace(send_message=AsyncMock()),
                group_chat_id=-1001,
            )
            dispatcher = SimpleNamespace(include_router=MagicMock())
            register(dispatcher, context)
            callback = SimpleNamespace(
                data="cfm:2026-10-11:Ответственный",
                from_user=SimpleNamespace(id=12345, username="alex"),
                message=None,
                answer=AsyncMock(),
            )

            await _confirmation_handler()(callback)

            self.assertTrue(participant["confirmed"])
            self.assertFalse(participant["group_update_sent"])
            context.bot.send_message.assert_not_awaited()
            self.assertIn("служение отключено", callback.answer.await_args.args[0])

        asyncio.run(run())

    def test_failed_confirmation_save_is_reported_and_retried_when_disabled(self):
        async def run():
            participant = {
                "name": "Алексей",
                "tg_id": 12345,
                "confirmed": False,
                "group_update_sent": False,
                "group_chat_id": -1001,
            }
            context = SimpleNamespace(
                interaction_logger=MagicMock(),
                debug_logger=MagicMock(),
                admin_id=67890,
                state_cache=SimpleNamespace(
                    state={
                        "sunday_date": "2026-10-11",
                        "group_chat_id": -1001,
                        "participants": {"Ответственный": participant},
                    },
                    save=MagicMock(
                        side_effect=[OSError("disk full"), None]
                    ),
                ),
                service_registry=SimpleNamespace(
                    get_service=MagicMock(return_value={"enabled": False})
                ),
                bot=SimpleNamespace(send_message=AsyncMock()),
                group_chat_id=-1001,
            )
            dispatcher = SimpleNamespace(include_router=MagicMock())
            register(dispatcher, context)
            handler = _confirmation_handler()

            def make_callback():
                return SimpleNamespace(
                    data="cfm:2026-10-11:Ответственный",
                    from_user=SimpleNamespace(id=12345, username="alex"),
                    message=None,
                    answer=AsyncMock(),
                )

            with patch("bot.handlers._notify_admin", new=AsyncMock()):
                first = make_callback()
                await handler(first)
                self.assertIn("Не удалось сохранить", first.answer.await_args.args[0])
                self.assertTrue(participant["confirmed"])
                self.assertFalse(participant["confirmation_persisted"])

                second = make_callback()
                await handler(second)

            self.assertIn("служение отключено", second.answer.await_args.args[0])
            self.assertNotIn("confirmation_persisted", participant)
            self.assertFalse(participant["group_update_sent"])
            context.bot.send_message.assert_not_awaited()
            self.assertEqual(context.state_cache.save.call_count, 2)

        asyncio.run(run())

    def test_group_update_save_failure_does_not_repeat_post_on_retry(self):
        async def run():
            participant = {
                "name": "Алексей",
                "tg_id": 12345,
                "confirmed": False,
                "group_update_sent": False,
            }
            state_cache = SimpleNamespace(
                state={
                    "sunday_date": "2026-10-11",
                    "participants": {"Ответственный": participant},
                },
                save=MagicMock(side_effect=[None, OSError("disk full"), None]),
            )
            context = SimpleNamespace(
                interaction_logger=MagicMock(),
                debug_logger=MagicMock(),
                admin_id=67890,
                state_cache=state_cache,
                bot=SimpleNamespace(send_message=AsyncMock(return_value=object())),
                group_chat_id=-100,
            )
            dispatcher = SimpleNamespace(include_router=MagicMock())
            register(dispatcher, context)
            handler = _confirmation_handler()
            callback = SimpleNamespace(
                data="cfm:2026-10-11:Ответственный",
                from_user=SimpleNamespace(id=12345, username="alex"),
                message=None,
                answer=AsyncMock(),
            )

            with patch("bot.handlers._notify_admin", new=AsyncMock()) as notify_admin:
                await handler(callback)

            self.assertTrue(participant["group_update_sent"])
            self.assertFalse(participant["group_update_persisted"])
            self.assertIn("не удалось сохранить", callback.answer.await_args.args[0])
            context.bot.send_message.assert_awaited_once()
            notify_admin.assert_awaited_once()

            with patch("bot.handlers._notify_admin", new=AsyncMock()):
                await handler(callback)

            self.assertTrue(participant["group_update_persisted"])
            self.assertEqual(context.bot.send_message.await_count, 1)
            self.assertEqual(state_cache.save.call_count, 3)

        asyncio.run(run())

    def test_concurrent_callbacks_send_only_one_group_update(self):
        async def run():
            entered = asyncio.Event()
            release = asyncio.Event()

            async def send_message(*_args, **_kwargs):
                entered.set()
                await release.wait()

            participant = {
                "name": "Алексей",
                "tg_id": 12345,
                "confirmed": False,
                "group_update_sent": False,
            }
            context = SimpleNamespace(
                interaction_logger=MagicMock(),
                debug_logger=MagicMock(),
                confirmation_locks={},
                state_cache=SimpleNamespace(
                    state={
                        "sunday_date": "2026-10-11",
                        "participants": {"Ответственный": participant},
                    },
                    save=MagicMock(),
                ),
                bot=SimpleNamespace(send_message=AsyncMock(side_effect=send_message)),
                group_chat_id=-100,
            )
            dispatcher = SimpleNamespace(include_router=MagicMock())
            register(dispatcher, context)
            handler = _confirmation_handler()

            def callback():
                return SimpleNamespace(
                    data="cfm:2026-10-11:Ответственный",
                    from_user=SimpleNamespace(id=12345, username="alex"),
                    message=None,
                    answer=AsyncMock(),
                )

            first = callback()
            second = callback()
            first_task = asyncio.create_task(handler(first))
            await entered.wait()
            second_task = asyncio.create_task(handler(second))
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(first_task, second_task)

            self.assertEqual(context.bot.send_message.await_count, 1)
            self.assertTrue(participant["group_update_sent"])
            self.assertEqual(
                second.answer.await_args.args[0],
                "Вы уже подтвердили участие",
            )

        asyncio.run(run())


class ServiceManagementHandlerTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.registry = ServiceRegistry(
            Path(self.temp_dir.name) / "registry.sqlite3"
        )
        self.registry.initialize(67890, -100)
        self.context = SimpleNamespace(
            interaction_logger=MagicMock(),
            debug_logger=MagicMock(),
            admin_id=67890,
            group_chat_id=-100,
            timezone=ZoneInfo("UTC"),
            service_registry=self.registry,
            bot=SimpleNamespace(
                send_message=AsyncMock(), delete_message=AsyncMock(), send_document=AsyncMock()
            ),
            load_service_task_assignments=AsyncMock(
                return_value={"Микшер": ["Имя из расписания"]}
            ),
        )
        self.dispatcher = SimpleNamespace(include_router=MagicMock())
        register(self.dispatcher, self.context)
        self.admin_router = self.dispatcher.include_router.call_args_list[0].args[0]

    @staticmethod
    def message(actor_id, text, chat_type="private"):
        return SimpleNamespace(
            from_user=SimpleNamespace(id=actor_id),
            chat=SimpleNamespace(type=chat_type, id=actor_id),
            text=text,
            users_shared=None,
            chat_shared=None,
            answer=AsyncMock(),
        )

    def test_poster_callback(self):
        async def run():
            callback = SimpleNamespace(message=self.message(1001, ""), from_user=SimpleNamespace(id=1001),
                                       data="poster:test", answer=AsyncMock())
            callback.message.caption = "Предпросмотр"
            callback.message.edit_caption = AsyncMock(side_effect=TelegramAPIError(MagicMock(), "failed"))
            handler = self.callback_handler("on_poster_approve")
            self.registry.poster_publisher = MagicMock()
            with patch("bot.posters.preview.approve_card", new_callable=AsyncMock) as approve:
                approve.return_value = "Одобрено · публикация 01.01.2027 в 19:00 мск"
                await handler(callback)
                callback.message.edit_caption.assert_awaited_once()
                for error, text in [(asyncio.TimeoutError(), "ожидания"), (PermissionError(), "прав"),
                                    (RuntimeError(), "Техническая")]:
                    approve.side_effect = error
                    await handler(callback)
                    self.assertIn(text, callback.answer.await_args.args[0])
                callback.answer.side_effect = TelegramAPIError(MagicMock(), "failed")
                await handler(callback)
                callback.message.answer.assert_awaited_once()
        asyncio.run(run())

    def callback_handler(self, name):
        return next(
            handler.callback
            for handler in self.admin_router.callback_query.handlers
            if handler.callback.__name__ == name
        )

    async def dialog_button(
        self, message, predicate, actor_id, router_instance=None
    ):
        target_router = router_instance or self.admin_router
        for _ in range(20):
            markup = message.answer.await_args.kwargs.get("reply_markup")
            buttons = [
                button
                for row in markup.inline_keyboard
                for button in row
            ] if markup else []
            button = next((item for item in buttons if predicate(item)), None)
            if button is not None:
                return button
            next_page = next(
                (
                    item for item in buttons
                    if item.callback_data
                    and item.callback_data.startswith("ui_page:")
                    and "Далее" in item.text
                ),
                None,
            )
            if next_page is None:
                break
            callback = SimpleNamespace(
                data=next_page.callback_data,
                from_user=SimpleNamespace(id=actor_id),
                message=message,
                answer=AsyncMock(),
            )
            page_handler = next(
                handler.callback
                for handler in target_router.callback_query.handlers
                if handler.callback.__name__ == "on_dialog_page"
            )
            await page_handler(callback)
        self.fail("Не удалось найти кнопку на страницах диалога")

    def test_text_in_personal_notifications_menu_gets_hint(self):
        async def run():
            actor_id = 4406
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Алексей", actor_id
            )
            command = self.message(actor_id, "/my_notifications")
            command_handler = next(
                item.callback
                for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_my_notifications"
            )
            await command_handler(command)
            text_handler = next(
                item.callback
                for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_service_parameter"
            )
            text = self.message(actor_id, "привет")

            await text_handler(text)

            self.assertEqual(
                text.answer.await_args.args[0],
                "Выберите действие кнопками меню.",
            )

        asyncio.run(run())

    def test_service_list_shows_all_eight_services_in_requested_order(self):
        async def run():
            handler = next(
                item.callback
                for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_services"
            )
            message = self.message(67890, "/services")
            await handler(message)

            markup = message.answer.await_args.kwargs["reply_markup"]
            self.assertEqual(
                [
                    [button.callback_data.rsplit(":", 1)[-1] for button in row]
                    for row in markup.inline_keyboard
                ],
                [
                    ["assembly"],
                    ["broadcast"],
                    ["kitchen", "sound"],
                    ["order", "office_cleaning"],
                    ["books", "children"],
                ],
            )
            self.assertEqual(sum(map(len, markup.inline_keyboard)), 8)
            self.assertFalse(
                any(
                    button.callback_data.startswith("ui_page:")
                    for row in markup.inline_keyboard
                    for button in row
                )
            )

        asyncio.run(run())

    def test_super_admin_can_configure_chat_admin_and_contact(self):
        async def run():
            handlers = self.admin_router.message.handlers
            direct_add = self.message(
                67890, "/service_admin_add sound 12345"
            )
            await handlers[2].callback(
                direct_add
            )
            self.assertEqual(self.registry.list_service_admins("sound"), [])
            confirmation_button = direct_add.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard[0][0]
            confirmation = SimpleNamespace(
                data=confirmation_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_shared_admin_confirmation")(
                confirmation
            )
            await handlers[4].callback(
                self.message(67890, "/service_chat sound -10022 on")
            )
            await handlers[5].callback(
                self.message(
                    67890,
                    "/service_contact sound Микшер | Алексей Иванов | "
                    "12345 | alex",
                )
            )
            disable = self.message(67890, "/service_chat assembly -10077 off")
            await handlers[4].callback(disable)
            await self.callback_handler("on_service_disable")(SimpleNamespace(
                data=self.callback_data_list(disable)[0],
                from_user=SimpleNamespace(id=67890),
                message=disable, answer=AsyncMock(),
            ))

            self.assertEqual(self.registry.list_service_admins("sound"), [12345])
            self.assertEqual(self.context.group_chat_id, -10077)
            service = next(
                service for service in self.registry.list_services()
                if service["id"] == "sound"
            )
            self.assertEqual(service["group_chat_id"], -10022)
            self.assertTrue(service["enabled"])
            assembly = self.registry.get_service("assembly")
            self.assertEqual(assembly["group_chat_id"], -10077)
            self.assertFalse(assembly["enabled"])
            self.assertEqual(
                self.registry.get_responsible_contact(
                    "sound", "Микшер", "Алексей Иванов"
                ),
                None,
            )

        asyncio.run(run())

    def test_notification_settings_require_guided_flow(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 12345)
            handler = self.admin_router.message.handlers[6].callback

            manual = self.message(
                12345,
                '/service_notify slides 2 17:30 | Текст группы | {}',
            )
            await handler(manual)
            self.assertIn(
                "пошагово",
                manual.answer.await_args.args[0],
            )
            service = next(
                service for service in self.registry.list_services()
                if service["id"] == "sound"
            )
            self.assertEqual(service["reminder_days"], 1)
            self.assertIsNone(service["group_template"])

        asyncio.run(run())

    def test_nav_keyboard_cancel_steps_back_and_home_opens_start(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 12345)
            await self.admin_router.message.handlers[6].callback(
                self.message(12345, "/service_notify")
            )
            nav = next(
                item.callback for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_nav_button"
            )

            async def press(data):
                callback = SimpleNamespace(
                    data=data,
                    from_user=SimpleNamespace(id=12345),
                    message=self.message(12345, ""),
                    answer=AsyncMock(),
                )
                callback.message.answer.return_value = SimpleNamespace(
                    message_id=700
                )
                handler = (
                    "on_service_selected" if data.startswith("service:")
                    else "on_group_reminder_action"
                )
                await self.callback_handler(handler)(callback)
                return callback.message.answer

            def buttons(answer):
                return [
                    item.callback_data
                    for row in answer.await_args.kwargs[
                        "reply_markup"
                    ].inline_keyboard
                    for item in row
                ]

            async def tap(text):
                message = self.message(12345, text)
                message.answer.return_value = SimpleNamespace(message_id=800)
                await nav(message)
                return message.answer

            root = await press("service:service_notify:sound")
            default = next(
                data for data in buttons(root)
                if data.startswith("group_reminder:default:")
            )
            screen = await press(default)
            # Корень настройки («✖️ Закрыть настройку») — уже второй
            # уровень: сначала подсказка с нижней клавиатурой.
            hint = root.await_args_list[0]
            self.assertEqual(hint.args[0], NAV_HINT)
            self.assertEqual(
                [b.text for b in hint.kwargs["reply_markup"].keyboard[0]],
                [NAV_CANCEL_TEXT, NAV_HOME_TEXT],
            )
            # На шаге ввода «Отмена» — как «Назад без изменения».
            edit = next(
                data for data in buttons(screen)
                if data.startswith("group_reminder:edit_default:")
            )
            await press(edit)
            back = await tap(NAV_CANCEL_TEXT)
            self.assertIn("шаблон по умолчанию", back.await_args.args[0])
            self.assertIsNone(
                next(
                    service for service in self.registry.list_services()
                    if service["id"] == "sound"
                )["group_template"]
            )
            # Ещё раз «Отмена» — «⬅️ К настройкам».
            menu = await tap(NAV_CANCEL_TEXT)
            self.assertTrue(any(
                data.startswith("group_reminder:default:")
                for data in buttons(menu)
            ))
            home = await tap(NAV_HOME_TEXT)
            self.assertTrue(any(
                data.startswith("menu:") for data in buttons(home)
            ))
            removal = self.context.bot.send_message.await_args_list[-1]
            self.assertIsInstance(
                removal.kwargs["reply_markup"], ReplyKeyboardRemove
            )

        asyncio.run(run())

    def test_stored_nav_hint_is_deleted_after_restart(self):
        async def run():
            # Подсказка осталась от прошлого запуска бота.
            self.registry.set_nav_hints(12345, [777, 778])
            def delete(chat_id, message_id):
                if message_id == 778:
                    raise TelegramAPIError(MagicMock(), "flood")

            self.context.bot.delete_message.side_effect = delete
            start = self.admin_router.message.handlers[8].callback
            await start(self.message(12345, "/start"))
            deleted = [
                call.kwargs["message_id"]
                for call in self.context.bot.delete_message.await_args_list
            ]
            self.assertIn(777, deleted)
            # Неудавшееся удаление остаётся в базе для следующей попытки.
            self.assertEqual(self.registry.get_nav_hints(12345), [778])

        asyncio.run(run())

    def test_nav_keyboard_middleware_installed_on_real_bot_session(self):
        from aiogram import Bot

        bot = Bot("123456:TEST-TOKEN")
        self.addCleanup(lambda: asyncio.run(bot.session.close()))
        context = SimpleNamespace(**{**vars(self.context), "bot": bot})
        register(SimpleNamespace(include_router=MagicMock()), context)
        self.assertEqual(
            [item.__name__ for item in bot.session.middleware],
            ["track_reply_keyboards"],
        )

    def test_nav_keyboard_removal_is_retried_and_start_without_menu_hides(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 12345)
            await self.admin_router.message.handlers[6].callback(
                self.message(12345, "/service_notify")
            )
            callback = SimpleNamespace(
                data="service:service_notify:sound",
                from_user=SimpleNamespace(id=12345),
                message=self.message(12345, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(callback)
            default = next(
                button.callback_data
                for row in callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith("group_reminder:default:")
            )
            callback.data = default
            await self.callback_handler("on_group_reminder_action")(callback)
            self.assertIn(
                NAV_HINT,
                [call.args[0] for call in callback.message.answer.await_args_list],
            )

            send = self.context.bot.send_message
            send.side_effect = TelegramAPIError(MagicMock(), "flood")
            start = self.admin_router.message.handlers[8].callback
            await start(self.message(12345, "/start"))
            failed = send.await_count
            self.assertGreaterEqual(failed, 1)
            # Клавиатура осталась у клиента — следующий /start убирает снова.
            send.side_effect = None
            await start(self.message(12345, "/start"))
            self.assertEqual(send.await_count, failed + 1)
            self.assertIsInstance(
                send.await_args.kwargs["reply_markup"], ReplyKeyboardRemove
            )
            await start(self.message(12345, "/start"))
            self.assertEqual(send.await_count, failed + 1)

        asyncio.run(run())

    def test_template_screens_offer_preview_and_field_help(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 12345)
            self.registry.set_service_default_template(
                67890, "sound", "Свой {sunday_date}"
            )
            await self.admin_router.message.handlers[6].callback(
                self.message(12345, "/service_notify")
            )
            self.context.get_template_preview = AsyncMock(return_value={
                "date": "25.10.2026", "text": "Готовый текст",
                "has_data": True, "error": None,
            })
            action = self.callback_handler("on_group_reminder_action")

            async def press(data):
                callback = SimpleNamespace(
                    data=data,
                    from_user=SimpleNamespace(id=12345),
                    message=self.message(12345, ""),
                    answer=AsyncMock(),
                )
                callback.message.answer.return_value = SimpleNamespace(
                    message_id=600
                )
                if data.startswith("service:"):
                    await self.callback_handler("on_service_selected")(callback)
                elif data.startswith("notify_back:"):
                    await self.callback_handler(
                        "on_notification_edit_back"
                    )(callback)
                else:
                    await action(callback)
                return callback.message.answer.await_args

            def button(call, prefix):
                return next(
                    item.callback_data
                    for row in call.kwargs["reply_markup"].inline_keyboard
                    for item in row
                    if item.callback_data.startswith(prefix)
                )

            root = await press("service:service_notify:sound")
            for screen, edit, kind, fields in (
                ("group_reminder:default:", "group_reminder:edit_default:",
                 "default", "{informational_notes} — "),
                ("group_reminder:report:", "group_reminder:edit_report:",
                 "report", "{confirmation_status} — "),
            ):
                template_screen = await press(button(root, screen))
                preview = await press(
                    button(template_screen, "group_reminder:tpl_preview:")
                )
                self.assertIn("Готовый текст", preview.args[0])
                self.assertIn("25.10.2026", preview.args[0])
                self.assertEqual(
                    self.context.get_template_preview.await_args.args,
                    ("sound", kind,
                     "Свой {sunday_date}" if kind == "default" else None),
                )
                back = await press(button(preview, "group_reminder:tpl_back:"))
                prompt = await press(button(back, edit))
                self.assertIn("\n• {service_name} — ", prompt.args[0])
                self.assertIn(fields, prompt.args[0])
                template_screen = await press(button(prompt, "notify_back:"))
                button(template_screen, "group_reminder:tpl_preview:")
                root = await press(
                    button(template_screen, "group_reminder:root_back:")
                )

        asyncio.run(run())

    def test_notification_step_back_keeps_session_and_root_close_has_navigation(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 12345)
            command = self.message(12345, "/service_notify")
            await self.admin_router.message.handlers[6].callback(command)
            service_callback = SimpleNamespace(
                data="service:service_notify:sound",
                from_user=SimpleNamespace(id=12345),
                message=self.message(12345, ""),
                answer=AsyncMock(),
            )
            service_callback.message.answer.return_value = SimpleNamespace(
                message_id=501
            )
            await self.callback_handler("on_service_selected")(service_callback)
            root_markup = service_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            group_button = next(
                button
                for row in root_markup.inline_keyboard
                for button in row
                if button.callback_data.startswith(
                    "group_reminder:default:sound:"
                )
            )
            edit_callback = SimpleNamespace(
                data=group_button.callback_data,
                from_user=SimpleNamespace(id=12345),
                message=self.message(12345, ""),
                answer=AsyncMock(),
            )
            edit_callback.message.answer.return_value = SimpleNamespace(
                message_id=502
            )
            await self.callback_handler("on_group_reminder_action")(
                edit_callback
            )
            edit_default_button = next(
                button
                for row in edit_callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith(
                    "group_reminder:edit_default:"
                )
            )
            edit_default_callback = SimpleNamespace(
                data=edit_default_button.callback_data,
                from_user=SimpleNamespace(id=12345),
                message=self.message(12345, ""),
                answer=AsyncMock(),
            )
            edit_default_callback.message.answer.return_value = SimpleNamespace(
                message_id=502
            )
            await self.callback_handler("on_group_reminder_action")(
                edit_default_callback
            )
            prompt_markup = edit_default_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            back_button = next(
                button
                for row in prompt_markup.inline_keyboard
                for button in row
                if button.callback_data.startswith("notify_back:")
            )
            back_callback = SimpleNamespace(
                data=back_button.callback_data,
                from_user=SimpleNamespace(id=12345),
                message=edit_default_callback.message,
                answer=AsyncMock(),
            )
            back_callback.message.answer.return_value = SimpleNamespace(
                message_id=503
            )
            await self.callback_handler("on_notification_edit_back")(
                back_callback
            )
            returned_markup = back_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            root_back = next(
                button
                for row in returned_markup.inline_keyboard
                for button in row
                if button.callback_data.startswith(
                    "group_reminder:root_back:"
                )
            )
            root_callback = SimpleNamespace(
                data=root_back.callback_data,
                from_user=SimpleNamespace(id=12345),
                message=back_callback.message,
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                root_callback
            )
            returned_markup = root_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            self.assertTrue(
                any(
                    button.callback_data.startswith("notify_finish:")
                    for row in returned_markup.inline_keyboard
                    for button in row
                )
            )
            self.assertEqual(
                self.registry.get_service("sound")["group_template"], None
            )

            close_button = next(
                button
                for row in returned_markup.inline_keyboard
                for button in row
                if button.text == "✖️ Закрыть настройку"
            )
            close_callback = SimpleNamespace(
                data=close_button.callback_data,
                from_user=SimpleNamespace(id=12345),
                message=self.message(12345, ""),
                answer=AsyncMock(),
            )
            close_callback.message.answer.return_value = SimpleNamespace(
                message_id=504
            )
            await self.callback_handler("on_notification_setting_cancel")(
                close_callback
            )
            result_markup = close_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            self.assertIn(
                "svc_tasks:open:sound",
                [button.callback_data for row in result_markup.inline_keyboard
                 for button in row],
            )
            self.assertIn(
                "📋 ЗВУК", close_callback.message.answer.await_args.args[0]
            )
            self.assertEqual(
                [
                    call.kwargs["message_id"]
                    for call in self.context.bot.delete_message.await_args_list
                    if isinstance(call.kwargs["message_id"], int)
                ],
                [501, 502, 502, 503, 503],
            )

        asyncio.run(run())

    def test_chat_picker_prompt_is_deleted_after_shared_chat_arrives(self):
        async def run():
            command = self.message(67890, "/service_chat")
            command_handler = next(
                item.callback
                for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_service_chat"
            )
            await command_handler(command)
            service_button = next(
                button
                for row in command.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith("service:service_chat:")
            )
            selection = SimpleNamespace(
                data=service_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(selection)
            action_selection = SimpleNamespace(
                data=f"service:service_chat_set:{service_button.callback_data.rsplit(':', 1)[1]}",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            action_selection.message.answer.return_value = SimpleNamespace(
                message_id=601
            )
            await self.callback_handler("on_service_selected")(action_selection)
            keyboard = action_selection.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            request_id = keyboard.keyboard[0][0].request_chat.request_id
            shared_message = SimpleNamespace(
                from_user=SimpleNamespace(id=67890),
                chat=SimpleNamespace(type="private", id=67890),
                chat_shared=SimpleNamespace(
                    request_id=request_id,
                    chat_id=-100601,
                    title="Test chat",
                ),
                answer=AsyncMock(),
            )
            chat_shared_handler = next(
                item.callback
                for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_chat_shared"
            )
            await chat_shared_handler(shared_message)

            self.context.bot.delete_message.assert_awaited_once_with(
                chat_id=67890, message_id=601
            )

        asyncio.run(run())

    def test_service_admin_can_use_guided_notification_setup(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 12345)
            self.registry.set_notification_settings(
                67890,
                "sound",
                reminder_days=2,
                reminder_time="17:00",
                group_template="Текст группы",
                personal_templates={
                    "Микшер": "Старый текст",
                    "Задача отсутствующая в этом графике": "Не удалять",
                },
            )
            message = self.message(12345, "/service_notify")
            await self.admin_router.message.handlers[6].callback(message)
            service_button = message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard[0][0]
            service_callback = SimpleNamespace(
                data=service_button.callback_data,
                from_user=SimpleNamespace(id=12345),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(service_callback)
            menu = service_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            reminders_button = next(
                button
                for row in menu.inline_keyboard
                for button in row
                if button.callback_data.startswith(
                    "group_reminder:list:sound:"
                )
            )
            edit_callback = SimpleNamespace(
                data=reminders_button.callback_data,
                from_user=SimpleNamespace(id=12345),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler(
                "on_group_reminder_action"
            )(edit_callback)
            rules_menu = edit_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            rule_button = next(
                button
                for row in rules_menu.inline_keyboard
                for button in row
                if button.callback_data.startswith("group_reminder:open:sound:")
            )
            rule_callback = SimpleNamespace(
                data=rule_button.callback_data,
                from_user=SimpleNamespace(id=12345),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                rule_callback
            )
            edit_rule_menu = rule_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            days_button = next(
                button
                for row in edit_rule_menu.inline_keyboard
                for button in row
                if button.text == "📅 Срок"
            )
            days_callback = SimpleNamespace(
                data=days_button.callback_data,
                from_user=SimpleNamespace(id=12345),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                days_callback
            )
            self.assertIn("0 до 6", days_callback.message.answer.await_args.args[0])
            staged_input = next(
                item.callback
                for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_service_parameter"
            )
            await staged_input(self.message(12345, "7"))
            updated_days = self.message(12345, "3")
            await staged_input(updated_days)
            rules_markup = updated_days.answer.await_args.kwargs["reply_markup"]
            back_to_list = next(
                button
                for row in rules_markup.inline_keyboard
                for button in row
                if button.callback_data.startswith("group_reminder:back:")
            )
            list_callback = SimpleNamespace(
                data=back_to_list.callback_data,
                from_user=SimpleNamespace(id=12345),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                list_callback
            )
            rules_menu = list_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            root_back = next(
                button
                for row in rules_menu.inline_keyboard
                for button in row
                if button.callback_data.startswith(
                    "group_reminder:root_back:"
                )
            )
            root_callback = SimpleNamespace(
                data=root_back.callback_data,
                from_user=SimpleNamespace(id=12345),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                root_callback
            )
            root_menu = root_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            finish_button = next(
                button
                for row in root_menu.inline_keyboard
                for button in row
                if button.text == "✅ Завершить и сохранить"
            )
            finish_callback = SimpleNamespace(
                data=finish_button.callback_data,
                from_user=SimpleNamespace(id=12345),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler(
                "on_notification_setting_finish"
            )(finish_callback)

            service = self.registry.get_service("sound")
            self.assertEqual(
                self.registry.list_group_reminders("sound")[0][
                    "reminder_days"
                ],
                3,
            )
            self.assertEqual(service["group_template"], "Текст группы")
            self.assertEqual(
                service["personal_templates"],
                {
                    "Микшер": "Старый текст",
                    "Задача отсутствующая в этом графике": "Не удалять",
                },
            )
            self.context.load_service_task_assignments.assert_not_awaited()
            result_markup = finish_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            self.assertEqual(
                {
                    button.text
                    for row in result_markup.inline_keyboard
                    for button in row
                },
                {"⚙️ К настройкам служения", "📋 К списку служений"},
            )

            retry_command = self.message(12345, "/service_notify")
            await self.admin_router.message.handlers[6].callback(retry_command)
            retry_service_callback = SimpleNamespace(
                data="service:service_notify:sound",
                from_user=SimpleNamespace(id=12345),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(
                retry_service_callback
            )
            retry_menu = retry_service_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            cancel_button = next(
                button
                for row in retry_menu.inline_keyboard
                for button in row
                if button.text == "✖️ Закрыть настройку"
            )
            cancel_callback = SimpleNamespace(
                data=cancel_button.callback_data,
                from_user=SimpleNamespace(id=12345),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_notification_setting_cancel")(
                cancel_callback
            )
            cancelled_service = self.registry.get_service("sound")
            self.assertEqual(
                self.registry.list_group_reminders("sound")[0][
                    "reminder_days"
                ],
                3,
            )

        asyncio.run(run())

    def test_group_reminder_preview_is_private_and_returns_to_card(self):
        async def run():
            self.context.get_group_reminder_preview = AsyncMock(
                return_value={
                    "date": "25.10.2026",
                    "send_date": "23.10.2026",
                    "time": "18:00",
                    "text": "Отрендеренное сообщение группы " + "🙂" * 5000,
                    "has_data": True,
                    "error": None,
                }
            )
            command = self.message(67890, "/service_notify")
            await self.admin_router.message.handlers[6].callback(command)
            service_callback = SimpleNamespace(
                data="service:service_notify:sound",
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(service_callback)
            settings = service_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            reminders_button = next(
                button
                for row in settings.inline_keyboard
                for button in row
                if button.callback_data.startswith("group_reminder:list:sound:")
            )
            reminders_callback = SimpleNamespace(
                data=reminders_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                reminders_callback
            )
            reminder_button = next(
                button
                for row in reminders_callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith(
                    "group_reminder:open:sound:"
                )
            )
            reminder_callback = SimpleNamespace(
                data=reminder_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            with patch(
                "bot.handlers.group_reminder_occurrence",
                return_value=(
                    date(2026, 10, 25), date(2026, 10, 24), None,
                ),
            ):
                await self.callback_handler("on_group_reminder_action")(
                    reminder_callback
                )
            card_markup = reminder_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            for label in ("👁 Предпросмотр", "📤 Отправить сейчас", "🗑 Удалить"):
                row = next(
                    row for row in card_markup.inline_keyboard
                    if any(button.text == label for button in row)
                )
                self.assertEqual([button.text for button in row], [label])
            card_text = reminder_callback.message.answer.await_args.args[0]
            self.assertIn("📅 Срок: за 1 дн.", card_text)
            self.assertIn("✉️ Отправка: 24.10.2026 в 18:00", card_text)
            preview_button = next(
                button
                for row in card_markup.inline_keyboard
                for button in row
                if button.text == "👁 Предпросмотр"
            )
            reminder_id = self.registry.list_group_reminders("sound")[0]["id"]
            self.assertEqual(
                preview_button.callback_data,
                f"group_reminder:preview:sound:{reminder_id}:"
                f"{preview_button.callback_data.split(':')[-1]}",
            )
            session_id = preview_button.callback_data.split(":")[-1]
            stale_preview = SimpleNamespace(
                data=(
                    f"group_reminder:preview:sound:{reminder_id}:"
                    f"{session_id}stale"
                ),
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                stale_preview
            )
            self.context.get_group_reminder_preview.assert_not_awaited()

            preview_callback = SimpleNamespace(
                data=preview_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                preview_callback
            )

            self.context.get_group_reminder_preview.assert_awaited_once_with(
                reminder_id
            )
            preview_text = preview_callback.message.answer.await_args.args[0]
            self.assertIn("👁 Предпросмотр · ЗВУК", preview_text)
            self.assertIn("📅 Собрание: 25.10.2026", preview_text)
            self.assertIn("✉️ Отправка: 23.10.2026 в 18:00", preview_text)
            self.assertIn("Отрендеренное сообщение группы", preview_text)
            self.assertIn("... (текст обрезан)", preview_text)
            back_button = preview_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard[0][0]
            self.assertEqual(back_button.text, "⬅️ К напоминанию")
            self.assertTrue(
                back_button.callback_data.startswith(
                    "group_reminder:back:sound:"
                )
            )
            self.context.bot.send_message.assert_not_awaited()

            back_callback = SimpleNamespace(
                data=back_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                back_callback
            )
            card_markup = back_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            preview_button = next(
                button
                for row in card_markup.inline_keyboard
                for button in row
                if button.text == "👁 Предпросмотр"
            )
            loader_started = asyncio.Event()
            release_loader = asyncio.Event()

            async def slow_preview(_reminder_id):
                loader_started.set()
                await release_loader.wait()
                return {
                    "date": "25.10.2026",
                    "time": "18:00",
                    "text": "Старый медленный предпросмотр",
                    "has_data": True,
                    "error": None,
                }

            self.context.get_group_reminder_preview.side_effect = slow_preview
            slow_callback = SimpleNamespace(
                data=preview_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            slow_preview_task = asyncio.create_task(
                self.callback_handler("on_group_reminder_action")(slow_callback)
            )
            await loader_started.wait()
            interrupt_callback = SimpleNamespace(
                data=f"group_reminder:back:sound:{session_id}",
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                interrupt_callback
            )
            release_loader.set()
            await slow_preview_task
            self.assertEqual(slow_callback.message.answer.await_count, 1)
            restored_card = interrupt_callback.message.answer.await_args.args[0]
            self.assertIn("<b>📝 Напоминание · ЗВУК</b>", restored_card)
            self.assertNotIn(
                "Старый медленный предпросмотр",
                restored_card,
            )

            card_markup = interrupt_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            preview_button = next(
                button
                for row in card_markup.inline_keyboard
                for button in row
                if button.text == "👁 Предпросмотр"
            )
            first_answer_started = asyncio.Event()
            second_answer_started = asyncio.Event()
            release_first_answer = asyncio.Event()
            release_second_answer = asyncio.Event()
            latest_loader_started = asyncio.Event()
            release_latest_loader = asyncio.Event()

            async def delayed_answer(release, started):
                started.set()
                await release.wait()

            async def delay_first_answer():
                await delayed_answer(
                    release_first_answer, first_answer_started
                )

            async def delay_second_answer():
                await delayed_answer(
                    release_second_answer, second_answer_started
                )

            async def latest_preview(_reminder_id):
                latest_loader_started.set()
                await release_latest_loader.wait()
                return {
                    "date": "25.10.2026",
                    "send_date": "24.10.2026",
                    "time": "18:00",
                    "text": "Только результат нового запроса",
                    "has_data": True,
                    "error": None,
                }

            self.context.get_group_reminder_preview.reset_mock()
            self.context.get_group_reminder_preview.side_effect = latest_preview
            first_request = SimpleNamespace(
                data=preview_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(side_effect=delay_first_answer),
            )
            second_request = SimpleNamespace(
                data=preview_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(side_effect=delay_second_answer),
            )
            first_request_task = asyncio.create_task(
                self.callback_handler("on_group_reminder_action")(
                    first_request
                )
            )
            await first_answer_started.wait()
            second_request_task = asyncio.create_task(
                self.callback_handler("on_group_reminder_action")(
                    second_request
                )
            )
            await second_answer_started.wait()
            release_second_answer.set()
            await latest_loader_started.wait()
            release_first_answer.set()
            await first_request_task
            release_latest_loader.set()
            await second_request_task
            self.assertEqual(
                self.context.get_group_reminder_preview.await_count,
                1,
            )
            self.assertEqual(first_request.message.answer.await_count, 0)
            self.assertIn(
                "Только результат нового запроса",
                second_request.message.answer.await_args.args[0],
            )

            list_callback = SimpleNamespace(
                data=f"group_reminder:list:sound:{session_id}",
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                list_callback
            )
            open_button = next(
                button
                for row in list_callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith(
                    "group_reminder:open:sound:"
                )
            )
            reopen_callback = SimpleNamespace(
                data=open_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                reopen_callback
            )
            preview_button = next(
                button
                for row in reopen_callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.text == "👁 Предпросмотр"
            )
            self.context.get_group_reminder_preview.side_effect = (
                ValueError("Групповое напоминание больше не существует.")
            )
            deleted_callback = SimpleNamespace(
                data=preview_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                deleted_callback
            )
            self.assertIn(
                "Групповое напоминание больше не существует.",
                deleted_callback.message.answer.await_args.args[0],
            )
            self.assertEqual(deleted_callback.answer.await_count, 1)
            deleted_markup = deleted_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            self.assertEqual(
                deleted_markup.inline_keyboard[0][0].text,
                "⬅️ К напоминаниям",
            )

            list_callback = SimpleNamespace(
                data=f"group_reminder:list:sound:{session_id}",
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                list_callback
            )
            open_button = next(
                button
                for row in list_callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith(
                    "group_reminder:open:sound:"
                )
            )
            open_callback = SimpleNamespace(
                data=open_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                open_callback
            )
            preview_button = next(
                button
                for row in open_callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.text == "👁 Предпросмотр"
            )
            self.context.get_group_reminder_preview.side_effect = RuntimeError(
                "corrupt workbook"
            )
            failed_callback = SimpleNamespace(
                data=preview_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=67890),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                failed_callback
            )
            self.assertIn(
                "Не удалось загрузить график. Попробуйте позже.",
                failed_callback.message.answer.await_args.args[0],
            )
            self.assertEqual(failed_callback.answer.await_count, 1)
            self.context.bot.send_message.assert_not_awaited()

        asyncio.run(run())

    def test_reminder_card_remains_editable_when_range_occurrence_conflicts(self):
        async def run():
            command = self.message(67890, "/service_notify")
            await self.admin_router.message.handlers[6].callback(command)
            service_callback = SimpleNamespace(
                data="service:service_notify:sound",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(service_callback)
            reminders_button = next(
                button
                for row in service_callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith(
                    "group_reminder:list:sound:"
                )
            )
            reminders_callback = SimpleNamespace(
                data=reminders_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                reminders_callback
            )
            reminder_button = next(
                button
                for row in reminders_callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith(
                    "group_reminder:open:sound:"
                )
            )
            card_callback = SimpleNamespace(
                data=reminder_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            with patch(
                "bot.handlers.group_reminder_occurrence",
                side_effect=ValueError(
                    "На 30.11 приходятся напоминания разных недель."
                ),
            ):
                await self.callback_handler("on_group_reminder_action")(
                    card_callback
                )

            card_text = card_callback.message.answer.await_args.args[0]
            card_markup = card_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            buttons = [
                button.text
                for row in card_markup.inline_keyboard
                for button in row
            ]
            self.assertIn(
                "На 30.11 приходятся напоминания разных недель.", card_text,
            )
            self.assertIn("📅 Срок", buttons)
            self.assertIn("🗓 Период", buttons)
            self.assertIn("👁 Предпросмотр", buttons)

        asyncio.run(run())

    async def _click(self, message, predicate, actor_id=12345):
        markup = message.answer.await_args.kwargs["reply_markup"]
        button = next(
            button
            for row in markup.inline_keyboard
            for button in row
            if predicate(button)
        )
        callback = SimpleNamespace(
            data=button.callback_data,
            from_user=SimpleNamespace(id=actor_id),
            message=SimpleNamespace(
                chat=SimpleNamespace(type="private", id=actor_id),
                answer=AsyncMock(),
            ),
            answer=AsyncMock(),
        )
        if button.callback_data.startswith("notify_back:"):
            handler_name = "on_notification_edit_back"
        elif button.callback_data.startswith("svc_tasks:"):
            handler_name = "on_service_tasks"
        elif button.callback_data.startswith("notify_cancel:"):
            handler_name = "on_notification_setting_cancel"
        elif button.callback_data.startswith("spub:"):
            handler_name = "on_schedule_publication"
        elif button.callback_data.startswith("rdy:"):
            handler_name = "on_readiness"
        elif button.callback_data.startswith("psum:"):
            handler_name = "on_personal_summary_page"
        elif button.callback_data.startswith("afield:"):
            handler_name = "on_assignment_field"
        elif button.callback_data.startswith("ui_page:"):
            handler_name = "on_dialog_page"
        else:
            handler_name = "on_group_reminder_action"
        await self.callback_handler(handler_name)(callback)
        return callback

    async def _type(self, text, actor_id=12345):
        parameter_handler = next(
            item.callback
            for item in self.admin_router.message.handlers
            if item.callback.__name__ == "on_service_parameter"
        )
        message = self.message(actor_id, text)
        await parameter_handler(message)
        return message

    async def _open_sound_reminders(self, actor_id=12345):
        self.registry.add_service_admin(67890, "sound", actor_id)
        command = self.message(actor_id, "/service_notify")
        await self.admin_router.message.handlers[6].callback(command)
        selection = SimpleNamespace(
            data="service:service_notify:sound",
            from_user=SimpleNamespace(id=actor_id),
            message=SimpleNamespace(
                chat=SimpleNamespace(type="private"),
                answer=AsyncMock(),
            ),
            answer=AsyncMock(),
        )
        await self.callback_handler("on_service_selected")(selection)
        return await self._click(
            selection.message,
            lambda button: button.text.startswith("⏰ Напоминания"),
            actor_id,
        )

    def test_group_reminder_ttl_settings_inherit_and_override(self):
        async def run():
            other_id = self.registry.add_group_reminder(
                67890, "sound", 2, "09:00", "Другой текст",
                allow_duplicate=True,
            )
            primary_id = self.registry.list_group_reminders("sound")[0]["id"]
            reminders = await self._open_sound_reminders()
            default_menu = await self._click(
                reminders.message,
                lambda button: button.text == "🗑 Срок по умолчанию",
            )
            reminders = await self._click(
                default_menu.message,
                lambda button: button.text == "⏳ 24 ч",
            )
            self.assertEqual(
                self.registry.get_service("sound")[
                    "group_reminder_ttl_hours"
                ],
                24,
            )

            card = await self._click(
                reminders.message, lambda button: button.text == "1"
            )
            ttl_menu = await self._click(
                card.message, lambda button: button.text == "🗑 Срок жизни"
            )
            stale_pick = next(
                button.callback_data
                for row in ttl_menu.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.text == "⏳ 1 ч"
            )
            card = await self._click(
                ttl_menu.message, lambda button: button.text == "⏳ 6 ч"
            )
            reminder = self.registry.list_group_reminders("sound")[0]
            self.assertEqual(reminder["ttl_hours"], 6)

            ttl_menu = await self._click(
                card.message, lambda button: button.text == "🗑 Срок жизни"
            )
            card = await self._click(
                ttl_menu.message,
                lambda button: button.text == "🏠 Как у служения",
            )
            self.assertIsNone(
                self.registry.list_group_reminders("sound")[0]["ttl_hours"]
            )
            self.assertIn("через 24 ч", card.message.answer.await_args.args[0])

            reminders = await self._click(
                card.message,
                lambda button: button.text == "⬅️ К напоминаниям",
            )
            other_card = await self._click(
                reminders.message, lambda button: button.text == "2"
            )
            other_ttl = await self._click(
                other_card.message,
                lambda button: button.text == "🗑 Срок жизни",
            )
            stale_callback = SimpleNamespace(
                data=stale_pick,
                from_user=SimpleNamespace(id=12345),
                message=self.message(12345, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                stale_callback
            )
            self.assertIsNone(
                self.registry.get_group_reminder(primary_id)["ttl_hours"]
            )
            self.assertIsNone(
                self.registry.get_group_reminder(other_id)["ttl_hours"]
            )
            stale_callback.answer.assert_awaited_once()
            self.assertIn(
                "устарел", stale_callback.answer.await_args.args[0].lower()
            )

        asyncio.run(run())

    def _sound_slots(self):
        return sorted(
            (
                (item["reminder_days"], item["reminder_time"], item["body"])
                for item in self.registry.list_group_reminders("sound")
            ),
            key=lambda slot: (slot[0], slot[1], slot[2] or ""),
        )

    async def _open_task_notifications(self, task=None):
        self.registry.add_service_admin(67890, "sound", 12345)
        opened = SimpleNamespace(
            data="svc_tasks:open:sound",
            from_user=SimpleNamespace(id=12345),
            message=self.message(12345, ""),
            answer=AsyncMock(),
        )
        await self.callback_handler("on_service_tasks")(opened)
        if task is None:
            return await self._click(
                opened.message, lambda button: button.text == "⏰ Напоминания"
            )
        card = await self._click(
            opened.message, lambda button: button.text == f"🟢 {task}"
        )
        return await self._click(
            card.message,
            lambda button: button.text == "⏰ Тексты",
        )

    def test_task_reminders_filter_weekday_status_and_empty_list(self):
        async def run():
            self.registry.set_service_task_day(67890, "sound", "звук", -4)
            self.registry.set_service_default_template(
                67890, "sound", "Общий шаблон {service_name}"
            )
            task_id = self.registry.add_group_reminder(
                67890, "sound", 1, "10:30", "Текст задачи\nВторая строка",
                task="звук",
            )
            self.registry.update_group_reminder(
                67890, task_id, enabled=False
            )
            root = await self._open_task_notifications("звук")
            menu = await self._click(
                root.message, lambda button: button.text.startswith("⏰ Напоминания")
            )
            text = menu.message.answer.await_args.args[0]
            self.assertIn("звук · напоминания", text)
            self.assertIn("1. ⏸ вт · 10:30 · Текст задачи", text)
            self.assertNotIn("Общий шаблон", text)
            self.assertNotIn("Вторая строка", text)
            card = await self._click(menu.message, lambda button: button.text == "1")
            self.assertIn("дня задачи — ср", card.message.answer.await_args.args[0])

            root = await self._open_task_notifications()
            menu = await self._click(
                root.message, lambda button: button.text.startswith("⏰ Напоминания")
            )
            text = menu.message.answer.await_args.args[0]
            self.assertIn("Всё служение · напоминания", text)
            self.assertIn("1. ✅ сб · 18:00 · Общий шаблон", text)
            self.assertNotIn("Текст задачи", text)

            root = await self._open_task_notifications("сборка")
            menu = await self._click(
                root.message, lambda button: button.text.startswith("⏰ Напоминания")
            )
            self.assertIn("Напоминаний нет", menu.message.answer.await_args.args[0])
            self.assertTrue(any(
                data.startswith("group_reminder:add:")
                for data in self.callback_data_list(menu.message)
            ))
            self.context.bot.send_message.assert_not_awaited()

        asyncio.run(run())

    def test_task_reminder_creation_keeps_scope_and_same_task_merge(self):
        async def run():
            self._preview_with_data()
            async def add(menu, body):
                await self._click(
                    menu, lambda button: button.text == "➕ Добавить напоминание"
                )
                await self._type("1")
                prompt = await self._type("18:00")
                self.assertIn("{task_responsibles}", prompt.answer.await_args.args[0])
                return await self._type(body)

            root = await self._open_task_notifications("звук")
            menu = await self._click(
                root.message, lambda button: button.text.startswith("⏰ Напоминания")
            )
            card = await add(menu.message, "Звук: {task_responsibles}")
            self.assertIn("📌 Задача: «звук»", card.answer.await_args.args[0])
            # Same time as the general reminder is not a duplicate.
            self.assertEqual(len(self.registry.list_group_reminders("sound")), 2)
            menu = await self._click(
                card, lambda button: button.text == "⬅️ К напоминаниям"
            )
            offer = await add(menu.message, "Второй текст")
            self.assertIn("🔗 Объединить", [
                button.text for row in offer.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard for button in row
            ])
            separate = await self._click(
                offer, lambda button: button.text == "➕ Отдельным сообщением"
            )
            reminders = self.registry.list_group_reminders("sound")
            self.assertEqual(
                [item["task"] for item in reminders], [None, "звук", "звук"]
            )
            self.assertIn("«звук»", separate.message.answer.await_args.args[0])

        asyncio.run(run())

    def test_scoped_reminder_task_change_moves_list_to_new_task(self):
        async def run():
            self.registry.add_group_reminder(
                67890, "sound", 2, "10:00", task="звук"
            )
            root = await self._open_task_notifications("звук")
            menu = await self._click(
                root.message, lambda button: button.text.startswith("⏰ Напоминания")
            )
            card = await self._click(menu.message, lambda button: button.text == "1")
            choices = await self._click(
                card.message, lambda button: button.text == "📌 Задача"
            )
            moved = await self._click(
                choices.message, lambda button: button.text.endswith(" сборка")
            )
            back = await self._click(
                moved.message, lambda button: button.text == "⬅️ К напоминаниям"
            )
            self.assertIn("сборка · напоминания", back.message.answer.await_args.args[0])
            self.assertEqual(len(self.callback_data_list(back.message)), 5)
            self.assertIn(
                "group_reminder:summary:",
                "\n".join(self.callback_data_list(back.message)),
            )

        asyncio.run(run())

    def test_taskless_service_has_general_notifications_entry(self):
        async def run():
            self.registry.add_service_admin(67890, "books", 12345)
            opened = SimpleNamespace(
                data="svc_tasks:open:books",
                from_user=SimpleNamespace(id=12345),
                message=self.message(12345, ""), answer=AsyncMock(),
            )
            await self.callback_handler("on_service_tasks")(opened)
            root = await self._click(
                opened.message, lambda button: button.text == "⏰ Напоминания"
            )
            self.assertIn("Всё служение", root.message.answer.await_args.args[0])
            menu = await self._click(
                root.message, lambda button: button.text.startswith("⏰ Напоминания")
            )
            self.assertTrue(any(
                data.startswith("group_reminder:add:books:")
                for data in self.callback_data_list(menu.message)
            ))

        asyncio.run(run())

    def test_reminder_list_pages_match_numbers_and_reject_old_page_buttons(self):
        async def run():
            for index in range(1, 8):
                self.registry.add_group_reminder(
                    67890, "sound", 1, f"{index:02}:00",
                    f"Текст {index} " + "длинный " * 20,
                )
            menu = await self._open_sound_reminders()
            labels = [
                button.text for row in menu.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard for button in row
            ]
            self.assertEqual([x for x in labels if x.isdecimal()],
                             ["1", "2", "3", "4", "5", "6"])
            self.assertIn("Страница 1/2", menu.message.answer.await_args.args[0])
            self.assertIn("…", menu.message.answer.await_args.args[0])
            page = await self._click(menu.message, lambda button: button.text == "➡️ Далее")
            self.assertIn("7. ✅", page.message.answer.await_args.args[0])
            stale = await self._click(menu.message, lambda button: button.text == "1")
            self.assertIn("устарел", stale.answer.await_args.args[0])
            stale.message.answer.assert_not_awaited()
            card = await self._click(page.message, lambda button: button.text == "7")
            self.assertIn("Текст 7", card.message.answer.await_args.args[0])
            back = await self._click(
                card.message, lambda button: button.text == "⬅️ К напоминаниям"
            )
            self.assertIn("Страница 2/2", back.message.answer.await_args.args[0])
            previous = await self._click(
                back.message, lambda button: button.text == "⬅️ Предыдущая"
            )
            self.assertIn("Страница 1/2", previous.message.answer.await_args.args[0])
            for callback in self.callback_data_list(previous.message):
                self.assertLessEqual(len(callback.encode("utf-8")), 64)

        asyncio.run(run())

    def test_notification_close_returns_card_rejects_stale_and_revoked_admin(self):
        async def run():
            old = await self._open_task_notifications("звук")
            current = await self._open_task_notifications()
            stale = await self._click(
                old.message, lambda button: button.text == "✖️ Закрыть настройку"
            )
            self.assertIn("устарел", stale.answer.await_args.args[0])
            stale.message.answer.assert_not_awaited()
            closed = await self._click(
                current.message, lambda button: button.text == "✖️ Закрыть настройку"
            )
            self.assertIn("📋 ЗВУК", closed.message.answer.await_args.args[0])
            self.assertIn("svc_tasks:open:sound", self.callback_data_list(closed.message))
            root = await self._open_task_notifications()
            self.registry.remove_service_admin(67890, "sound", 12345)
            denied = await self._click(
                root.message, lambda button: button.text == "✖️ Закрыть настройку"
            )
            self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])
            denied.message.answer.assert_not_awaited()

        asyncio.run(run())

    def test_guided_notification_setup_adds_independent_reminder(self):
        async def run():
            menu = await self._open_sound_reminders()
            add = await self._click(
                menu.message,
                lambda button: button.text == "➕ Добавить напоминание",
            )
            # An existing «1 дн. 18:00» reminder must not trigger a warning
            # before the new reminder's schedule is entered.
            self.assertIn(
                "шаг 1 из 3", add.message.answer.await_args.args[0]
            )
            self.assertNotIn(
                "уже есть", add.message.answer.await_args.args[0]
            )
            await self._type("3")
            time_step = await self._type("10:30")
            self.assertIn(
                "шаг 3 из 3", time_step.answer.await_args.args[0]
            )
            card = await self._click(
                time_step,
                lambda button: button.text == "📝 Шаблон по умолчанию",
            )

            self.assertEqual(
                self._sound_slots(),
                [(1, "18:00", None), (3, "10:30", None)],
            )
            self.assertIn(
                "📝 Напоминание",
                card.message.answer.await_args.args[0],
            )

        asyncio.run(run())

    def test_send_now_rejects_same_event_moved_to_another_source_week(self):
        async def run():
            self.registry.set_group_chat(67890, "sound", -100555, enabled=True)
            self.registry.add_group_reminder(67890, "sound", 1, "10:30", task="звук")
            self.context.get_group_reminder_preview = AsyncMock(return_value={
                "has_data": True, "text": "Исполнитель", "date": "30.12.2026",
                "event_date": "2026-12-30", "schedule_state": ["unchanged"],
                "assignment_weeks": ["2026-12-27"],
            })
            self.context.group_preview_state = MagicMock(return_value=["unchanged"])
            self.context.reminder_task_weeks = MagicMock(return_value=["2027-01-03"])
            root = await self._open_task_notifications("звук")
            menu = await self._click(root.message, lambda b: b.text.startswith("⏰ Напоминания"))
            card = await self._click(menu.message, lambda b: b.text == "1")
            confirm = await self._click(card.message, lambda b: b.text == "📤 Отправить сейчас")
            self.context.bot.send_message.reset_mock()
            rejected = await self._click(confirm.message, lambda b: b.text == "✅ Отправить")
            self.context.bot.send_message.assert_not_awaited()
            self.assertIn("График изменился", rejected.answer.await_args.args[0])

        asyncio.run(run())

    def test_send_now_posts_preview_to_service_chat(self):
        async def run():
            self.registry.set_group_chat(67890, "sound", -100555, enabled=True)
            self.context.get_group_reminder_preview = AsyncMock(return_value={
                "has_data": True, "text": "Напоминание сейчас", "date": "25.10.2026",
                "event_date": "2026-10-25", "schedule_state": ["plan-a"],
            })
            self.context.group_preview_state = MagicMock(return_value=["plan-a"])
            menu = await self._open_sound_reminders()
            card = await self._click(
                menu.message, lambda button: button.text == "1"
            )
            confirm = await self._click(
                card.message, lambda button: button.text == "📤 Отправить сейчас"
            )
            self.assertIn("Напоминание сейчас", confirm.message.answer.await_args.args[0])
            self.context.bot.send_message.reset_mock()
            sent = await self._click(
                confirm.message, lambda button: button.text == "✅ Отправить"
            )
            self.assertEqual(
                self.context.bot.send_message.await_args.args[0], -100555
            )
            self.assertIn("Отправлено", sent.answer.await_args.args[0])
            changed_plan = await self._click(
                card.message, lambda button: button.text == "📤 Отправить сейчас"
            )
            self.context.group_preview_state.return_value = ["plan-b"]
            self.context.bot.send_message.reset_mock()
            rejected = await self._click(
                changed_plan.message, lambda button: button.text == "✅ Отправить"
            )
            self.context.bot.send_message.assert_not_awaited()
            self.assertIn("График изменился", rejected.answer.await_args.args[0])
            self.context.group_preview_state.return_value = ["plan-a"]
            # Смена чата после предпросмотра — нужен новый предпросмотр.
            again = await self._click(
                card.message, lambda button: button.text == "📤 Отправить сейчас"
            )
            self.registry.set_group_chat(67890, "sound", -100777, enabled=True)
            self.context.bot.send_message.reset_mock()
            await self._click(
                again.message, lambda button: button.text == "✅ Отправить"
            )
            self.context.bot.send_message.assert_not_awaited()
            # Повторное нажатие той же кнопки ничего не отправляет.
            self.context.bot.send_message.reset_mock()
            await self._click(
                confirm.message, lambda button: button.text == "✅ Отправить"
            )
            self.context.bot.send_message.assert_not_awaited()

        asyncio.run(run())

    def test_manual_reminder_delivers_to_max_with_or_without_telegram(self):
        from tests.test_max_api import mock_max

        async def run():
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(67890, "sound"), -9001, "Команда",
            )
            client, session, _ = mock_max()
            self.context.get_group_reminder_preview = AsyncMock(return_value={
                "has_data": True, "text": "Ручное напоминание", "date": "25.10.2026",
                "event_date": "2026-10-25",
            })
            for telegram in (False, True):
                if telegram:
                    self.registry.set_group_chat(67890, "sound", -100555, enabled=True)
                menu = await self._open_sound_reminders()
                card = await self._click(menu.message, lambda button: button.text == "1")
                confirm = await self._click(card.message, lambda b: b.text == "📤 Отправить сейчас")
                self.context.bot.send_message.reset_mock()
                sent = await self._click(confirm.message, lambda b: b.text == "✅ Отправить")
                self.assertIn("MAX: в очереди", sent.answer.await_args.args[0])
                self.assertEqual(self.context.bot.send_message.await_count, int(telegram))
                await self._click(confirm.message, lambda b: b.text == "✅ Отправить")
                batch = self.registry.pending_max_messages("sound")
                self.assertEqual(sum(m["event_key"].startswith("manual:") for m in batch), 1)
                await client.deliver(self.registry, logging.getLogger(__name__))
                call = session.request.call_args
                self.assertEqual(call.kwargs["params"], {"chat_id": "-9001", "disable_link_preview": "true"})
                self.assertEqual(call.kwargs["json"]["text"], "Ручное напоминание")
                self.assertEqual(self.registry.pending_max_messages("sound"), [])

            confirm = await self._click(card.message, lambda b: b.text == "📤 Отправить сейчас")
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(67890, "sound"), -9002, "Новый чат",
            )
            link = self.registry.pending_max_link(67890, "sound")
            self.registry.confirm_max_link(67890, "sound", link["digest"][:12])
            self.context.bot.send_message.reset_mock()
            rejected = await self._click(confirm.message, lambda b: b.text == "✅ Отправить")
            self.assertIn("устарел", rejected.answer.await_args.args[0])
            self.context.bot.send_message.assert_not_awaited()
            self.assertFalse(any(m["event_key"].startswith("manual:")
                                 for m in self.registry.pending_max_messages("sound")))

        asyncio.run(run())

    def test_manual_reminder_rejects_empty_preview_and_stale_empty_confirmation(self):
        import inspect
        async def run():
            self.registry.set_group_chat(67890, "sound", -100555, enabled=True)
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(67890, "sound"), -9001, "Команда",
            )
            self.context.get_group_reminder_preview = AsyncMock(return_value={
                "has_data": True, "text": " \n", "date": "25.10.2026", "event_date": "2026-10-25",
            })
            menu = await self._open_sound_reminders()
            card = await self._click(menu.message, lambda button: button.text == "1")
            rejected = await self._click(card.message, lambda button: button.text == "📤 Отправить сейчас")
            self.assertIn("текст пуст", rejected.message.answer.await_args.args[0])
            self.context.get_group_reminder_preview.return_value["text"] = "Valid reminder"
            menu = await self._open_sound_reminders()
            card = await self._click(menu.message, lambda button: button.text == "1")
            confirm = await self._click(card.message, lambda button: button.text == "📤 Отправить сейчас")
            state = inspect.getclosurevars(self.callback_handler("on_group_reminder_action")).nonlocals
            state["pending_inputs"][12345]["send_now"]["text"] = "\n"
            self.context.bot.send_message.reset_mock()
            rejected = await self._click(confirm.message, lambda button: button.text == "✅ Отправить")
            self.assertIn("Текст напоминания пуст", rejected.answer.await_args.args[0])
            self.context.bot.send_message.assert_not_awaited()
            self.assertFalse(any(m["event_key"].startswith("manual:")
                                 for m in self.registry.pending_max_messages("sound")))
        asyncio.run(run())

    def test_assignment_field_picker_preserves_text_and_rejects_stale_choices(self):
        from bot.assignment_fields import assignment_field

        async def run():
            self.registry.set_group_chat(67890, "order", -100556, enabled=True)
            self.registry.set_group_chat(67890, "kitchen", -100557, enabled=True)
            self.registry.add_service_task(67890, "kitchen", "Скатерти")
            reminder = self.registry.list_group_reminders("sound")[0]
            before = reminder["body"]
            menu = await self._open_sound_reminders()
            card = await self._click(menu.message, lambda button: button.text == "1")
            edit = await self._click(card.message, lambda button: button.text == "✏️ Текст")
            sources = await self._click(
                edit.message,
                lambda button: button.text == "🔗 Назначения другого служения",
            )
            order_name = self.registry.get_service("order")["name"]
            choices = await self._click(
                sources.message, lambda button: button.text.endswith(order_name),
            )
            field = await self._click(
                choices.message, lambda button: button.text.endswith("старший"),
            )
            self.assertIn(
                assignment_field("order", "старший"),
                field.message.answer.await_args.args[0],
            )
            self.assertEqual(self.registry.get_group_reminder(reminder["id"])["body"], before)
            for value in self.callback_data_list(choices.message):
                self.assertLessEqual(len(value.encode()), 64)
            stale = await self._click(
                choices.message, lambda button: button.text.endswith("Все задачи"),
            )
            self.assertIn("устарел", stale.answer.await_args.args[0])
            saved = await self._type(
                "Назначения:\n" + assignment_field("order", "старший"),
            )
            self.assertIn("Напоминание", saved.answer.await_args.args[0])
            self.assertEqual(
                self.registry.get_group_reminder(reminder["id"])["body"],
                "Назначения:\n" + assignment_field("order", "старший"),
            )
            edit = await self._click(saved, lambda button: button.text == "✏️ Текст")
            sources = await self._click(
                edit.message,
                lambda button: button.text == "🔗 Назначения другого служения",
            )
            kitchen_name = self.registry.get_service("kitchen")["name"]
            tasks = await self._click(
                sources.message, lambda button: button.text.endswith(kitchen_name),
            )
            labels = [
                button.text for row in tasks.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard for button in row
                if ":task:" in button.callback_data
            ]
            tasks = await self._click(
                tasks.message,
                lambda button: button.callback_data.startswith("ui_page:")
                and "➡️" in button.text,
            )
            labels.extend(
                button.text for row in tasks.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard for button in row
                if ":task:" in button.callback_data
            )
            self.assertEqual(
                [next(name for name in ("Все задачи", "старший", "в смене", "Скатерти", "пироги")
                      if label.endswith(name)) for label in labels],
                ["Все задачи", "старший", "в смене", "Скатерти", "пироги"],
            )
            self.registry.remove_service_admin(67890, "sound", 12345)
            denied = await self._click(
                tasks.message, lambda button: button.text.endswith("пироги"),
            )
            self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])
            denied.message.answer.assert_not_awaited()

        asyncio.run(run())

    def test_send_now_rechecks_related_assignments_and_passes_manual_context(self):
        async def run():
            self.registry.set_group_chat(67890, "sound", -100555, enabled=True)
            self.context.get_group_reminder_preview = AsyncMock(return_value={
                "has_data": True, "text": "Назначения", "date": "25.10.2026",
                "event_date": "2026-10-25", "schedule_state": ["local"],
                "assignment_state": ("2026-10-25", "related-a"),
            })
            self.context.group_preview_state = MagicMock(return_value=["local"])
            self.context.assignment_fields_state = MagicMock(
                return_value=("2026-10-25", "related-b"),
            )
            menu = await self._open_sound_reminders()
            card = await self._click(menu.message, lambda button: button.text == "1")
            confirm = await self._click(
                card.message, lambda button: button.text == "📤 Отправить сейчас",
            )
            self.assertTrue(
                self.context.get_group_reminder_preview.await_args.kwargs["manual"],
            )
            self.context.bot.send_message.reset_mock()
            rejected = await self._click(
                confirm.message, lambda button: button.text == "✅ Отправить",
            )
            self.context.bot.send_message.assert_not_awaited()
            self.assertIn("Связанные назначения", rejected.answer.await_args.args[0])
            again = await self._click(
                card.message, lambda button: button.text == "📤 Отправить сейчас",
            )
            self.registry.set_service_default_template(
                67890, "sound", "Новый шаблон {week_task_assignments}",
            )
            stale = await self._click(
                again.message, lambda button: button.text == "✅ Отправить",
            )
            self.context.bot.send_message.assert_not_awaited()
            self.assertIn("устарел", stale.answer.await_args.args[0])

        asyncio.run(run())

    def test_assignment_picker_pages_and_preserves_new_reminder_draft(self):
        async def run():
            menu = await self._open_sound_reminders()
            await self._click(
                menu.message, lambda button: button.text == "➕ Добавить напоминание",
            )
            await self._type("3")
            text_step = await self._type("10:30")
            services = [
                {"id": f"source{index}", "name": f"Служение {index}", "enabled": True}
                for index in range(15)
            ]
            with patch.object(self.registry, "list_services", return_value=services):
                picker = await self._click(
                    text_step,
                    lambda button: button.text == "🔗 Назначения другого служения",
                )
            buttons = [
                button for row in picker.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard for button in row
            ]
            page_button = next(
                button for button in buttons
                if button.callback_data.startswith("ui_page:") and "➡️" in button.text
            )
            page = await self._click(
                picker.message, lambda button: button is page_button,
            )
            for value in self.callback_data_list(page.message):
                self.assertLessEqual(len(value.encode()), 64)
            await self._type("Неделя:\n{week_task_assignments}")
            self.assertIn((3, "10:30", "Неделя:\n{week_task_assignments}"), self._sound_slots())
            stale = await self._click(
                picker.message, lambda button: button.callback_data.startswith("afield:"),
            )
            self.assertIn("устарел", stale.answer.await_args.args[0])

        asyncio.run(run())

    def test_reminder_card_navigates_between_service_reminders(self):
        async def run():
            self.registry.add_group_reminder(67890, "sound", 3, "10:30")
            menu = await self._open_sound_reminders()
            first = await self._click(
                menu.message, lambda button: button.text == "1"
            )
            text = first.message.answer.await_args.args[0]
            self.assertIn("📋 Напоминание 1 из 2", text)
            labels = [
                button.text
                for row in first.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
            ]
            self.assertIn("➡️ Следующее", labels)
            self.assertNotIn("⬅️ Предыдущее", labels)

            second = await self._click(
                first.message, lambda button: button.text == "➡️ Следующее"
            )
            text = second.message.answer.await_args.args[0]
            self.assertIn("за 3 дн.", text)
            self.assertIn("📋 Напоминание 2 из 2", text)
            back = await self._click(
                second.message, lambda button: button.text == "⬅️ Предыдущее"
            )
            self.assertIn("за 1 дн.", back.message.answer.await_args.args[0])

            stale = await self._click(
                first.message, lambda button: button.text == "➡️ Следующее"
            )
            self.assertIsNotNone(stale.answer.await_args)

        asyncio.run(run())

    def test_reminder_picker_rejects_recreated_task_with_same_name(self):
        from bot.identity_rehearsal import prepare_test_catalog

        prepare_test_catalog(self.registry)
        self.registry.add_service_task(67890, "sound", "Повтор")

        async def run():
            menu = await self._open_sound_reminders()
            card = await self._click(menu.message, lambda button: button.text == "1")
            tasks = await self._click(card.message, lambda button: button.text == "📌 Задача")
            with self.registry._connection() as db:
                db.execute("DELETE FROM service_tasks WHERE service_id='sound' AND name='Повтор'")
            self.registry.add_service_task(67890, "sound", "Повтор")
            picked = await self._click(tasks.message, lambda button: button.text.endswith(" Повтор"))
            self.assertIn("изменилась", picked.answer.await_args.args[0])
            self.assertIsNone(self.registry.list_group_reminders("sound")[0]["task"])

        asyncio.run(run())

    def test_task_picker_cannot_replay_an_index_on_another_reminder(self):
        async def run():
            self.registry.add_group_reminder(67890, "sound", 3, "10:30")
            menu = await self._open_sound_reminders()
            first = await self._click(menu.message, lambda button: button.text == "1")
            old = await self._click(first.message, lambda button: button.text == "📌 Задача")
            back = await self._click(old.message, lambda button: button.text == "⬅️ К напоминанию")
            second = await self._click(back.message, lambda button: button.text == "➡️ Следующее")
            wrong = await self._click(back.message, lambda button: button.text == "📌 Задача")
            self.assertIn("устарел", wrong.answer.await_args.args[0])
            fresh = await self._click(second.message, lambda button: button.text == "📌 Задача")
            expired = await self._click(old.message, lambda button: button.text.endswith(" звук"))
            self.assertIn("устарел", expired.answer.await_args.args[0])
            self.assertEqual([r["task"] for r in self.registry.list_group_reminders("sound")], [None, None])
            await self._click(fresh.message, lambda button: button.text.endswith(" звук"))
            self.assertEqual([r["task"] for r in self.registry.list_group_reminders("sound")], [None, "звук"])

        asyncio.run(run())

    def test_reminder_task_can_be_chosen_on_card(self):
        async def run():
            menu = await self._open_sound_reminders()
            card = await self._click(
                menu.message, lambda button: button.text == "1"
            )
            self.assertIn("📌 Задача: все задачи", card.message.answer.await_args.args[0])
            tasks = await self._click(
                card.message, lambda button: button.text == "📌 Задача"
            )
            picked = await self._click(
                tasks.message, lambda button: button.text.endswith(" звук")
            )
            self.assertIn("📌 Задача: «звук»", picked.message.answer.await_args.args[0])
            reminder = self.registry.list_group_reminders("sound")[0]
            self.assertEqual(reminder["task"], "звук")
            stale = await self._click(
                tasks.message, lambda button: button.text == "📋 Все задачи"
            )
            self.assertIn("устарел", stale.answer.await_args.args[0])
            again = await self._click(
                picked.message, lambda button: button.text == "📌 Задача"
            )
            await self._click(
                again.message, lambda button: button.text == "📋 Все задачи"
            )
            self.assertIsNone(self.registry.list_group_reminders("sound")[0]["task"])

        asyncio.run(run())

    def test_chat_screens_have_way_back(self):
        async def run():
            menu = SimpleNamespace(
                data="service:service_chat:sound",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(menu)
            labels = [
                button.text
                for row in menu.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
            ]
            self.assertEqual(labels, ["Telegram", "MAX", "⬅️ К настройкам", "? справка"])

            picker = SimpleNamespace(
                data="service:service_chat_set:sound",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(picker)
            keyboard = picker.message.answer.await_args.kwargs["reply_markup"]
            self.assertEqual(keyboard.keyboard[1][0].text, "⬅️ Назад")
            back = self.message(67890, "⬅️ Назад")
            await self.message_handler("on_service_parameter")(back)
            self.assertIn("› Групповой чат", back.answer.await_args.args[0])

        asyncio.run(run())

    def test_here_command_stores_chat_topic_for_service_admin(self):
        async def run():
            handler = self.message_handler("on_here_command")
            private = self.message(67890, "/here")
            await handler(private)
            self.assertIn("в нужной теме", private.answer.await_args.args[0])

            self.registry.set_group_chat(67890, "sound", -100777, enabled=True)
            self.registry.set_group_chat(67890, "broadcast", -100777, enabled=True)
            group = self.message(67890, "/here", chat_type="supergroup")
            group.chat.id = -100777
            group.message_thread_id = 42
            group.is_topic_message = True
            await handler(group)
            self.assertIn("/here sound", group.answer.await_args.args[0])

            card = SimpleNamespace(
                data="service:service_settings:sound",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            card.message.answer.return_value = SimpleNamespace(message_id=77)
            await self.callback_handler("on_service_selected")(card)
            self.assertEqual(card.message.answer.await_args.args[0], "<b>📋 ЗВУК · 🟢 включено</b>")
            other = SimpleNamespace(
                data="service:service_settings:broadcast",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            other.message.answer.return_value = SimpleNamespace(message_id=88)
            await self.callback_handler("on_service_selected")(other)
            self.assertNotIn("/here", other.message.answer.await_args.args[0])
            notification = self.message(67890, "/service_notify broadcast")
            notification.answer.return_value = SimpleNamespace(message_id=89)
            await self.message_handler("on_service_notify")(notification)
            group.text = "/here Звук"
            # Личный чат недоступен: ссылка на старую карточку сохраняется.
            self.context.bot.send_message.side_effect = RuntimeError("blocked")
            await handler(group)
            self.context.bot.send_message.side_effect = None
            self.context.bot.send_message.return_value = SimpleNamespace(
                message_id=99
            )
            self.context.bot.send_message.reset_mock()
            self.context.bot.delete_message.reset_mock()
            await handler(group)
            deleted = [
                call.kwargs["message_id"]
                for call in self.context.bot.delete_message.await_args_list
            ]
            self.assertEqual(deleted, [77])
            self.assertIn("в эту тему", group.answer.await_args.args[0])
            private_texts = [
                call.args[1]
                for call in self.context.bot.send_message.await_args_list
                if call.args[0] == 67890
            ]
            self.assertIn("✅ Тема чата сохранена", private_texts[0])
            self.assertEqual(private_texts[-1], "<b>📋 ЗВУК · 🟢 включено</b>")
            self.context.bot.delete_message.assert_awaited()
            self.assertEqual(
                self.registry.get_service("sound")["group_thread_id"], 42
            )
            self.assertIsNone(
                self.registry.get_service("broadcast")["group_thread_id"]
            )

            card.data = "service:service_chat:sound"
            card.message.message_id = 77
            card.message.answer.reset_mock()
            await self.callback_handler("on_service_selected")(card)
            card.message.answer.assert_not_awaited()
            markup = self.context.bot.send_message.await_args.kwargs["reply_markup"]
            actions = {b.callback_data for row in markup.inline_keyboard for b in row}
            self.assertIn("hr:month:sound", actions)
            self.assertIn("ht:open:sound", actions)
            self.assertIn("hsvc:back_to_services:list", actions)
            card.data = "hsvc:back_to_services:list"
            card.message.message_id = 99
            await self.callback_handler("on_service_selected")(card)
            card.message.answer.assert_awaited()

            self.assertIn("Служения", card.message.answer.await_args.args[0])
            self.context.bot.delete_message.assert_any_await(chat_id=67890, message_id=99)
            # После ещё одного /here админ переходит командой на новое личное меню.
            self.context.bot.send_message.return_value = SimpleNamespace(message_id=101)
            await handler(group)
            services_menu = self.message(67890, "/services")
            services_menu.answer.return_value = SimpleNamespace(message_id=102)
            await self.message_handler("on_services")(services_menu)
            card.message.message_id = 101
            card.message.answer.reset_mock()
            await self.callback_handler("on_service_selected")(card)
            card.message.answer.assert_not_awaited()

            for payload, name in (("hr:month:sound", "on_readiness"), ("ht:open:sound", "on_service_tasks")):
                card.data = payload
                await self.callback_handler(name)(card)
                card.message.answer.assert_not_awaited()
                self.assertIn("устарела", str(card.answer.await_args))
            card.data = "hsvc:back_to_services:list"

            self.context.bot.delete_message.assert_any_await(chat_id=67890, message_id=101)

            # Telegram подтвердил отправку карточки уже после открытия /services.
            started, release = asyncio.Event(), asyncio.Event()
            async def delay_card(*args, **kwargs):
                if kwargs.get("reply_markup"):
                    started.set()
                    await release.wait()
                return SimpleNamespace(message_id=103)
            self.context.bot.send_message.side_effect = delay_card
            refresh = asyncio.create_task(handler(group))
            await asyncio.wait_for(started.wait(), timeout=3)
            services_menu.answer.return_value = SimpleNamespace(message_id=104)
            await self.message_handler("on_services")(services_menu)
            release.set()
            await refresh
            self.context.bot.send_message.side_effect = None
            self.context.bot.delete_message.assert_any_await(chat_id=67890, message_id=103)
            card.message.message_id = 103
            card.message.answer.reset_mock()
            await self.callback_handler("on_service_selected")(card)
            card.message.answer.assert_not_awaited()

            services = self.registry.list_services()
            broadcast = next(service for service in services if service["id"] == "broadcast")
            broadcast["aliases"].append("sound")
            group.text = "/here sound"
            group.message_thread_id = 43
            with patch.object(self.registry, "list_services", return_value=services):
                await handler(group)
            self.assertEqual(self.registry.get_service("sound")["group_thread_id"], 43)
            self.assertIsNone(self.registry.get_service("broadcast")["group_thread_id"])

            stranger = self.message(55555, "/here sound", chat_type="supergroup")
            stranger.chat.id = -100777
            await handler(stranger)
            self.assertIn("только администратор", stranger.answer.await_args.args[0])

            general = self.message(67890, "/here sound", chat_type="supergroup")
            general.chat.id = -100777
            await handler(general)
            self.assertIn("в общую тему", general.answer.await_args.args[0])
            self.assertIsNone(
                self.registry.get_service("sound")["group_thread_id"]
            )

        asyncio.run(run())

    def test_cancelled_add_wizard_creates_nothing(self):
        async def run():
            menu = await self._open_sound_reminders()
            add = await self._click(
                menu.message,
                lambda button: button.text == "➕ Добавить напоминание",
            )
            await self._type("2")
            time_step = await self._type("09:00")
            back = await self._click(
                time_step,
                lambda button: button.callback_data.startswith("notify_back:"),
            )

            self.assertEqual(self._sound_slots(), [(1, "18:00", None)])
            self.assertIn(
                "напоминания", back.message.answer.await_args.args[0]
            )
            del add

        asyncio.run(run())

    def test_add_wizard_rejects_invalid_days_and_time(self):
        async def run():
            menu = await self._open_sound_reminders()
            await self._click(
                menu.message,
                lambda button: button.text == "➕ Добавить напоминание",
            )
            wrong_days = await self._type("9")
            self.assertIn(
                "от 0 до 6", wrong_days.answer.await_args.args[0]
            )
            await self._type("2")
            wrong_time = await self._type("25:00")
            self.assertIn("HH:MM", wrong_time.answer.await_args.args[0])
            self.assertEqual(self._sound_slots(), [(1, "18:00", None)])

        asyncio.run(run())

    def test_same_slot_offers_merge_with_rendered_preview(self):
        async def run():
            self.context.get_group_reminder_preview = AsyncMock(
                return_value={
                    "date": "25.10.2026",
                    "send_date": "24.10.2026",
                    "time": "18:00",
                    "text": "Итоговый текст для группы",
                    "has_data": True,
                    "error": None,
                }
            )
            existing_id = self.registry.list_group_reminders("sound")[0]["id"]
            self.registry.set_group_reminder_ttl(
                67890, existing_id, 24
            )
            menu = await self._open_sound_reminders()
            await self._click(
                menu.message,
                lambda button: button.text == "➕ Добавить напоминание",
            )
            await self._type("1")
            await self._type("18:00")
            merge_screen = await self._type("Не забудьте ноты! {sunday_date}")

            screen_text = merge_screen.answer.await_args.args[0]
            self.assertIn("уже есть напоминание", screen_text)
            self.assertIn("срок жизни основного", screen_text)
            self.assertIn("24 ч", screen_text)
            self.assertIn("Итоговый текст для группы", screen_text)
            self.assertIn("25.10.2026", screen_text)
            loader_args = self.context.get_group_reminder_preview.await_args
            self.assertEqual(loader_args.args[0], existing_id)
            merged_body = loader_args.args[1]
            self.assertTrue(
                merged_body.endswith("\n\nНе забудьте ноты! {sunday_date}")
            )
            self.assertIn("{task_assignments}", merged_body)

            await self._click(
                merge_screen, lambda button: button.text == "🔗 Объединить"
            )
            self.assertEqual(
                self._sound_slots(), [(1, "18:00", merged_body)]
            )
            self.assertEqual(
                self.registry.get_group_reminder(existing_id)["ttl_hours"],
                24,
            )

        asyncio.run(run())

    def test_same_slot_can_still_be_saved_separately(self):
        async def run():
            menu = await self._open_sound_reminders()
            await self._click(
                menu.message,
                lambda button: button.text == "➕ Добавить напоминание",
            )
            await self._type("1")
            await self._type("18:00")
            merge_screen = await self._type("Отдельный текст")
            # Without a preview loader the merged template is shown instead.
            self.assertIn(
                "Отдельный текст", merge_screen.answer.await_args.args[0]
            )
            await self._click(
                merge_screen,
                lambda button: button.text == "➕ Отдельным сообщением",
            )
            self.assertEqual(
                self._sound_slots(),
                [(1, "18:00", None), (1, "18:00", "Отдельный текст")],
            )

        asyncio.run(run())

    def test_merge_ttl_conflict_preserves_draft_and_requires_confirmation(self):
        async def run():
            self._preview_with_data()
            self.registry.set_group_reminder_default_ttl(67890, "sound", 6)
            menu = await self._open_sound_reminders()
            await self._click(
                menu.message,
                lambda button: button.text == "➕ Добавить напоминание",
            )
            await self._type("1")
            await self._type("18:00")
            merge_screen = await self._type("Новый текст")
            self.assertIn("уже есть напоминание", merge_screen.answer.await_args.args[0])
            self.registry.set_group_reminder_default_ttl(67890, "sound", 24)
            conflict = await self._click(
                merge_screen, lambda button: button.text == "🔗 Объединить"
            )
            self.assertIn("24 ч", conflict.message.answer.await_args.args[0])
            self.assertIn("Новый текст", conflict.message.answer.await_args.args[0])
            self.assertEqual(self._sound_slots(), [(1, "18:00", None)])
            await self._click(
                conflict.message,
                lambda button: button.text == "➕ Отдельным сообщением",
            )
            self.assertEqual(
                self._sound_slots(),
                [(1, "18:00", None), (1, "18:00", "Новый текст")],
            )

        asyncio.run(run())

    def test_same_slot_and_same_text_keeps_one_reminder(self):
        async def run():
            menu = await self._open_sound_reminders()
            await self._click(
                menu.message,
                lambda button: button.text == "➕ Добавить напоминание",
            )
            await self._type("1")
            text_step = await self._type("18:00")
            same = await self._click(
                text_step,
                lambda button: button.text == "📝 Шаблон по умолчанию",
            )
            self.assertIn(
                "с таким же текстом", same.message.answer.await_args.args[0]
            )
            self.assertIn(
                "срок жизни основного",
                same.message.answer.await_args.args[0],
            )
            await self._click(
                same.message,
                lambda button: button.text == "🔗 Оставить одно",
            )
            self.assertEqual(self._sound_slots(), [(1, "18:00", None)])

        asyncio.run(run())

    def test_merge_cancel_keeps_reminders_unchanged(self):
        async def run():
            menu = await self._open_sound_reminders()
            await self._click(
                menu.message,
                lambda button: button.text == "➕ Добавить напоминание",
            )
            await self._type("1")
            await self._type("18:00")
            merge_screen = await self._type("Другой текст")
            await self._click(
                merge_screen, lambda button: button.text == "✖️ Отмена"
            )
            self.assertEqual(self._sound_slots(), [(1, "18:00", None)])

        asyncio.run(run())

    def _preview_with_data(self):
        async def preview(reminder_id, body=None):
            return {
                "date": "25.10.2026",
                "send_date": "24.10.2026",
                "time": "18:00",
                "text": body or "Текст",
                "has_data": True,
                "error": None,
            }

        self.context.get_group_reminder_preview = AsyncMock(side_effect=preview)

    def test_changing_schedule_onto_taken_slot_merges_into_existing(self):
        async def run():
            self._preview_with_data()
            existing_id = self.registry.list_group_reminders("sound")[0]["id"]
            self.registry.update_group_reminder(
                67890, existing_id, body="Первый текст"
            )
            other_id = self.registry.add_group_reminder(
                67890, "sound", 2, "18:00", "Второй текст"
            )
            menu = await self._open_sound_reminders()
            card = await self._click(
                menu.message,
                lambda button: button.callback_data.startswith(
                    f"group_reminder:open:sound:{other_id}:"
                ),
            )
            await self._click(
                card.message, lambda button: button.text == "📅 Срок"
            )
            merge_screen = await self._type("1")
            self.assertIn(
                "Первый текст\n\nВторой текст",
                merge_screen.answer.await_args.args[0],
            )
            merged = await self._click(
                merge_screen, lambda button: button.text == "🔗 Объединить"
            )

            self.assertEqual(
                self._sound_slots(),
                [(1, "18:00", "Первый текст\n\nВторой текст")],
            )
            self.assertIsNone(self.registry.get_group_reminder(other_id))
            self.assertIn(
                "Первый текст", merged.message.answer.await_args.args[0]
            )

        asyncio.run(run())

    def test_slot_with_other_period_is_not_merged(self):
        async def run():
            self._preview_with_data()
            existing_id = self.registry.list_group_reminders("sound")[0]["id"]
            self.registry.set_group_reminder_period(
                67890, existing_id, date(2099, 1, 4), None,
                today=date(2026, 10, 20),
            )
            other_id = self.registry.add_group_reminder(
                67890, "sound", 2, "18:00", "Второй текст"
            )
            menu = await self._open_sound_reminders()
            card = await self._click(
                menu.message,
                lambda button: button.callback_data.startswith(
                    f"group_reminder:open:sound:{other_id}:"
                ),
            )
            await self._click(
                card.message, lambda button: button.text == "📅 Срок"
            )
            offer = await self._type("1")
            self.assertIn(
                "разными периодами не объединяются",
                offer.answer.await_args.args[0],
            )
            labels = [
                button.text
                for row in offer.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
            ]
            self.assertFalse(any("Объединить" in label for label in labels))
            self.assertEqual(
                self.registry.get_group_reminder(other_id)["reminder_days"], 2
            )
            await self._click(offer, lambda button: button.text == "➕ Отдельно")
            self.assertEqual(
                self.registry.get_group_reminder(other_id)["reminder_days"], 1
            )

        asyncio.run(run())

    def test_period_picker_includes_current_week_when_approved_range_is_active(self):
        async def run():
            menu = await self._open_sound_reminders()
            card = await self._click(
                menu.message,
                lambda button: button.callback_data.startswith(
                    "group_reminder:open:sound:"
                ),
            )
            with patch("bot.handlers.datetime") as clock, patch(
                "bot.handlers.schedule_plan.approved_range_week",
                return_value=((-3, 1), "звук", {}),
            ):
                clock.now.return_value = datetime(
                    2026, 11, 30, 12, 0, tzinfo=ZoneInfo("UTC"),
                )
                period = await self._click(
                    card.message, lambda button: button.text == "🗓 Период",
                )

            buttons = [
                button
                for row in period.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
            ]
            self.assertIn("🗓 29.11", [button.text for button in buttons])

        asyncio.run(run())

    def test_merge_is_not_offered_without_schedule_preview(self):
        async def run():
            self.context.get_group_reminder_preview = AsyncMock(
                return_value={
                    "date": "25.10.2026", "send_date": "24.10.2026",
                    "time": "18:00", "text": "", "has_data": False,
                    "error": "Не удалось загрузить график. Попробуйте позже.",
                }
            )
            menu = await self._open_sound_reminders()
            await self._click(
                menu.message,
                lambda button: button.text == "➕ Добавить напоминание",
            )
            await self._type("1")
            await self._type("18:00")
            screen = await self._type("Другой текст")

            labels = [
                button.text
                for row in screen.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
            ]
            self.assertNotIn("🔗 Объединить", labels)
            self.assertIn("➕ Отдельным сообщением", labels)
            self.assertIn(
                "нельзя проверить длину", screen.answer.await_args.args[0]
            )

        asyncio.run(run())

    def test_disabled_reminder_is_not_a_merge_target(self):
        async def run():
            existing_id = self.registry.list_group_reminders("sound")[0]["id"]
            self.registry.update_group_reminder(
                67890, existing_id, enabled=False
            )
            menu = await self._open_sound_reminders()
            await self._click(
                menu.message,
                lambda button: button.text == "➕ Добавить напоминание",
            )
            await self._type("1")
            text_step = await self._type("18:00")
            await self._click(
                text_step,
                lambda button: button.text == "📝 Шаблон по умолчанию",
            )

            self.assertEqual(
                self._sound_slots(),
                [(1, "18:00", None), (1, "18:00", None)],
            )

        asyncio.run(run())

    def test_old_merge_button_cannot_confirm_newer_offer(self):
        async def run():
            self._preview_with_data()
            menu = await self._open_sound_reminders()
            await self._click(
                menu.message,
                lambda button: button.text == "➕ Добавить напоминание",
            )
            await self._type("1")
            await self._type("18:00")
            first_offer = await self._type("Первый")
            old_merge = next(
                button.callback_data
                for row in first_offer.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.text == "🔗 Объединить"
            )
            await self._click(
                first_offer, lambda button: button.text == "✖️ Отмена"
            )
            rules = self.registry.list_group_reminders("sound")
            session_id = old_merge.rsplit(":", 1)[1]
            await self.callback_handler("on_group_reminder_action")(
                SimpleNamespace(
                    data=f"group_reminder:add:sound:{session_id}",
                    from_user=SimpleNamespace(id=12345),
                    message=SimpleNamespace(
                        chat=SimpleNamespace(type="private", id=12345),
                        answer=AsyncMock(),
                    ),
                    answer=AsyncMock(),
                )
            )
            await self._type("1")
            await self._type("18:00")
            await self._type("Второй")
            stale = SimpleNamespace(
                data=old_merge,
                from_user=SimpleNamespace(id=12345),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private", id=12345),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(stale)

            self.assertIn("устарел", stale.answer.await_args.args[0])
            self.assertEqual(
                [item["body"] for item in self.registry.list_group_reminders(
                    "sound"
                )],
                [rules[0]["body"]],
            )

        asyncio.run(run())

    def test_old_notification_buttons_cannot_change_new_session(self):
        async def run():
            async def begin_session():
                command = self.message(67890, "/service_notify")
                await self.admin_router.message.handlers[6].callback(command)
                service_callback = SimpleNamespace(
                    data="service:service_notify:sound",
                    from_user=SimpleNamespace(id=67890),
                    message=SimpleNamespace(
                        chat=SimpleNamespace(type="private"),
                        answer=AsyncMock(),
                    ),
                    answer=AsyncMock(),
                )
                await self.callback_handler("on_service_selected")(
                    service_callback
                )
                return service_callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ]

            first_menu = await begin_session()
            first_buttons = [
                button
                for row in first_menu.inline_keyboard
                for button in row
            ]
            old_buttons = {
                "reminders": next(
                    button.callback_data for button in first_buttons
                    if button.callback_data.startswith(
                        "group_reminder:list:"
                    )
                ),
                "finish": next(
                    button.callback_data for button in first_buttons
                    if button.callback_data.startswith("notify_finish:")
                ),
                "cancel": next(
                    button.callback_data for button in first_buttons
                    if button.callback_data.startswith("notify_cancel:")
                ),
            }
            second_menu = await begin_session()
            current_finish = next(
                button.callback_data
                for row in second_menu.inline_keyboard
                for button in row
                if button.callback_data.startswith("notify_finish:")
            )
            self.assertNotEqual(
                old_buttons["finish"], current_finish
            )

            for callback_name, old_data in (
                (
                    "on_group_reminder_action",
                    old_buttons["reminders"],
                ),
                (
                    "on_notification_setting_finish",
                    old_buttons["finish"],
                ),
                (
                    "on_notification_setting_cancel",
                    old_buttons["cancel"],
                ),
            ):
                callback = SimpleNamespace(
                    data=old_data,
                    from_user=SimpleNamespace(id=67890),
                    message=SimpleNamespace(
                        chat=SimpleNamespace(type="private"),
                        answer=AsyncMock(),
                    ),
                    answer=AsyncMock(),
                )
                await self.callback_handler(callback_name)(callback)
                self.assertIn(
                    "устарела",
                    callback.answer.await_args.args[0].lower(),
                )

            finish_callback = SimpleNamespace(
                data=current_finish,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler(
                "on_notification_setting_finish"
            )(finish_callback)
            self.assertEqual(
                self.registry.get_service("sound")["reminder_days"], 1
            )

        asyncio.run(run())

    def test_notification_callbacks_answer_when_access_check_hits_database_error(self):
        async def run():
            edit = SimpleNamespace(
                data="group_reminder:default:sound:session",
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            finish = SimpleNamespace(
                data="notify_finish:sound:session",
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            with patch.object(
                self.registry,
                "is_service_admin",
                side_effect=sqlite3.OperationalError("database is locked"),
            ), patch.object(
                self.registry, "is_super_admin", return_value=False
            ):
                await self.callback_handler("on_group_reminder_action")(
                    edit
                )
                await self.callback_handler("on_notification_setting_finish")(
                    finish
                )

            self.assertIn("устарела", edit.answer.await_args.args[0])
            self.assertEqual(finish.answer.await_args.args[0], "Не удалось проверить права.")
            self.context.debug_logger.exception.assert_any_call(
                "Не удалось проверить права на сохранение настроек служения"
            )

        asyncio.run(run())

    def test_personal_template_prompt_displays_single_braced_names(self):
        async def run():
            self.context.load_service_task_assignments = AsyncMock(
                return_value={
                    "Микшер": {
                        "names": ["Алексей"],
                        "is_informational": False,
                    },
                    "Причастие": {
                        "names": [],
                        "is_informational": True,
                    },
                }
            )
            command = self.message(67890, "/service_notify")
            await self.admin_router.message.handlers[6].callback(command)
            service_callback = SimpleNamespace(
                data="service:service_notify:sound",
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(service_callback)
            menu = service_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            personal_button = next(
                button
                for row in menu.inline_keyboard
                for button in row
                if button.text.startswith("📝 Личные шаблоны")
            )
            personal_callback = SimpleNamespace(
                data=personal_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_notification_setting_edit")(
                personal_callback
            )
            task_keyboard = personal_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            task_button = next(
                button
                for row in task_keyboard.inline_keyboard
                for button in row
                if button.text == "ℹ️ Причастие · инфо"
            )
            self.assertTrue(
                any(
                    button.text.endswith("Микшер")
                    for row in task_keyboard.inline_keyboard
                    for button in row
                )
            )
            task_callback = SimpleNamespace(
                data=task_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_notify_task_choice")(
                task_callback
            )
            prompt = task_callback.message.answer.await_args.args[0]
            self.assertIn("ℹ️ Причастие · инфо", prompt)
            for placeholder in (
                "{name}",
                "{task}",
                "{service_name}",
                "{sunday_date}",
                "{telegram_id}",
                "{username}",
            ):
                self.assertIn(placeholder, prompt)
                self.assertNotIn("{" + placeholder + "}", prompt)

        asyncio.run(run())

    def test_template_edit_prompts_show_saved_text_and_upcoming_preview(self):
        async def run():
            self.registry.set_notification_settings(
                67890,
                "sound",
                reminder_days=1,
                reminder_time="18:00",
                group_template="Сохранённая группа: {service_name}",
                personal_templates={"Микшер": "Сохранённый текст {name}"},
            )
            with closing(sqlite3.connect(self.registry.path)) as connection:
                connection.execute(
                    "UPDATE services SET group_template = ? WHERE id = ?",
                    ("Напоминание: {tg_responsible}", "sound"),
                )
                connection.commit()
            self.context.prepare_service_test_previews = AsyncMock(
                return_value={
                    "sunday_date": date(2026, 10, 11),
                    "group_text": "Пример группы на воскресенье",
                    "example_group_template": (
                        "Напоминание о служении «{service_name}» в воскресенье "
                        "{sunday_date}:\n{task_assignments}"
                    ),
                    "example_group_text": "Пример с задачами и ответственными",
                    "personal_messages": [
                        {
                            "task": "Микшер",
                            "name": "Алексей",
                            "telegram_id": "12345",
                            "text": "Пример личного сообщения",
                        }
                    ],
                    "issues": [],
                }
            )
            command = self.message(67890, "/service_notify")
            await self.admin_router.message.handlers[6].callback(command)
            service_callback = SimpleNamespace(
                data="service:service_notify:sound",
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(
                service_callback
            )
            menu = service_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            group_button = next(
                button
                for row in menu.inline_keyboard
                for button in row
                if button.text == "📝 Шаблон по умолчанию"
            )
            group_callback = SimpleNamespace(
                data=group_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                group_callback
            )
            group_prompt = group_callback.message.answer.await_args.args[0]
            self.assertIn("Напоминание: {tg_responsible}", group_prompt)
            edit_default_button = next(
                button
                for row in group_callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith(
                    "group_reminder:edit_default:"
                )
            )
            edit_default_callback = SimpleNamespace(
                data=edit_default_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                edit_default_callback
            )
            self.assertIn(
                "{service_name}",
                edit_default_callback.message.answer.await_args.args[0],
            )
            staged_input = next(
                item.callback
                for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_service_parameter"
            )
            invalid_group = self.message(67890, "{unknown}")
            await staged_input(invalid_group)
            self.assertIn(
                "не поддерживается",
                invalid_group.answer.await_args.args[0],
            )
            self.assertEqual(
                self.registry.get_service("sound")["group_template"],
                "Напоминание: {tg_responsible}",
            )
            valid_group = self.message(67890, "Новое {service_name}")
            await staged_input(valid_group)
            self.assertEqual(
                self.registry.get_service("sound")["group_template"],
                "Напоминание: {tg_responsible}",
            )
            root_back = next(
                button
                for row in valid_group.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith(
                    "group_reminder:root_back:"
                )
            )
            root_callback = SimpleNamespace(
                data=root_back.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_group_reminder_action")(
                root_callback
            )
            menu = root_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]

            personal_button = next(
                button
                for row in menu.inline_keyboard
                for button in row
                if button.text.startswith("📝 Личные шаблоны")
            )
            personal_callback = SimpleNamespace(
                data=personal_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_notification_setting_edit")(
                personal_callback
            )
            task_button = next(
                button
                for row in personal_callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.text.endswith("Микшер")
            )
            task_callback = SimpleNamespace(
                data=task_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_notify_task_choice")(
                task_callback
            )
            personal_prompt = task_callback.message.answer.await_args.args[0]
            self.assertIn("Сохранённый текст {name}", personal_prompt)
            self.assertIn("Пример личного сообщения", personal_prompt)
            self.assertEqual(
                self.context.prepare_service_test_previews.await_args.kwargs[
                    "personal_templates"
                ],
                {"Микшер": "Сохранённый текст {name}"},
            )
            invalid_personal = self.message(67890, "{name.attribute}")
            await staged_input(invalid_personal)
            self.assertIn(
                "не поддерживается",
                invalid_personal.answer.await_args.args[0],
            )
            valid_personal = self.message(67890, "Новое личное {name}")
            await staged_input(valid_personal)
            finish_button = next(
                button
                for row in valid_personal.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith("notify_finish:")
            )
            finish_callback = SimpleNamespace(
                data=finish_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_notification_setting_finish")(
                finish_callback
            )
            self.assertEqual(
                self.registry.get_service("sound")["group_template"],
                "Новое {service_name}",
            )
            self.assertEqual(
                self.registry.get_service("sound")["personal_templates"][
                    "Микшер"
                ],
                "Новое личное {name}",
            )

        asyncio.run(run())

    def test_service_contact_uses_task_choice_and_native_user_picker(self):
        async def run():
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Имя из расписания", 11111
            )
            command = self.message(67890, "/service_contact sound")
            await self.admin_router.message.handlers[5].callback(command)
            task_button = command.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard[0][0]
            self.assertEqual(task_button.text, "🎚️ Микшер")

            task_callback = SimpleNamespace(
                data=task_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            task_handler = next(
                handler.callback
                for handler in self.admin_router.callback_query.handlers
                if handler.callback.__name__ == "on_task_choice"
            )
            await task_handler(task_callback)
            name_markup = task_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            name_button = name_markup.inline_keyboard[0][0]
            self.assertIn(
                "Привязано 1 из 1",
                task_callback.message.answer.await_args.args[0],
            )
            self.assertTrue(name_button.text.startswith("✅ "))
            self.assertNotIn(
                "11111",
                name_button.text,
            )
            name_callback = SimpleNamespace(
                data=name_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            name_handler = next(
                handler.callback
                for handler in self.admin_router.callback_query.handlers
                if handler.callback.__name__ == "on_contact_person_choice"
            )
            await name_handler(name_callback)
            user_button = name_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ].keyboard[0][0]
            self.assertIsNotNone(user_button.request_users)

            share_message = self.message(67890, None)
            share_message.users_shared = SimpleNamespace(
                request_id=user_button.request_users.request_id,
                users=[
                    SimpleNamespace(
                        user_id=22222,
                        first_name="Новый",
                        last_name="Пользователь",
                        username="new_user",
                    )
                ],
            )
            user_handler = next(
                handler.callback
                for handler in self.admin_router.message.handlers
                if handler.callback.__name__ == "on_users_shared"
            )
            await user_handler(share_message)
            confirmation = share_message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard[0][0]
            self.assertIn("Микшер", share_message.answer.await_args.args[0])
            self.assertIn(
                "Имя из расписания",
                share_message.answer.await_args.args[0],
            )

            confirm_callback = SimpleNamespace(
                data=confirmation.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            confirm_handler = next(
                handler.callback
                for handler in self.admin_router.callback_query.handlers
                if handler.callback.__name__ == "on_shared_admin_confirmation"
            )
            await confirm_handler(confirm_callback)
            self.assertEqual(
                self.registry.get_responsible_contact(
                    "sound", "Микшер", "Имя из расписания"
                ),
                {"telegram_id": 22222, "username": "new_user"},
            )

        asyncio.run(run())

    def test_service_sync_refreshes_schedule_and_shows_existing_links(self):
        async def run():
            self.context.load_service_task_assignments = AsyncMock(
                return_value={
                    "Микшер": {
                        "names": ["Имя из расписания"],
                        "is_informational": False,
                    },
                    "Праздник": {
                        "names": ["Пометка"],
                        "is_informational": True,
                    },
                }
            )
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Имя из расписания", 11111
            )
            command = self.message(67890, "/service_sync")
            sync_handler = next(
                item.callback
                for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_service_sync"
            )
            await sync_handler(command)

            service_button = await self.dialog_button(
                command,
                lambda button: button.callback_data
                == "service:service_sync:sound",
                67890,
            )
            callback = SimpleNamespace(
                data=service_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(callback)

            self.context.load_service_task_assignments.assert_awaited_once_with(
                "sound"
            )
            output = "\n".join(
                call.args[0]
                for call in callback.message.answer.await_args_list
                if call.args
            )
            task_button = next(
                button
                for call in callback.message.answer.await_args_list
                for row in (call.kwargs.get("reply_markup").inline_keyboard
                    if call.kwargs.get("reply_markup")
                    else [])
                for button in row
                if button.text.endswith("Микшер")
            )
            task_callback = SimpleNamespace(
                data=task_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_task_choice")(task_callback)
            contact_screen = task_callback.message.answer.await_args
            self.assertIn("Привязано 1 из 1", contact_screen.args[0])
            self.assertNotIn("Праздник", output)
            self.assertNotIn("Праздник", contact_screen.args[0])
            self.assertTrue(
                contact_screen.kwargs["reply_markup"]
                .inline_keyboard[0][0].text.startswith("✅ ")
            )
            self.assertIn(
                "Имя из расписания",
                contact_screen.kwargs["reply_markup"]
                .inline_keyboard[0][0].text,
            )
            self.assertNotIn("ID 11111", output)
            self.assertNotIn("11111", output)
            self.assertNotIn("11111", contact_screen.args[0])

        asyncio.run(run())

    def test_service_sync_does_not_claim_success_when_schedule_load_fails(self):
        async def run():
            self.context.load_service_task_assignments = AsyncMock(
                side_effect=RuntimeError("schedule unavailable")
            )
            command = self.message(67890, "/service_sync")
            await next(
                item.callback
                for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_service_sync"
            )(command)
            service_callback = SimpleNamespace(
                data="service:service_sync:sound",
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )

            await self.callback_handler("on_service_selected")(
                service_callback
            )

            replies = [
                call.args[0]
                for call in service_callback.message.answer.await_args_list
            ]
            self.assertTrue(any("загружаю" in text for text in replies))
            self.assertTrue(any("Не удалось прочитать график служений" in text for text in replies))
            self.assertFalse(any("График загружен" in text for text in replies))

        asyncio.run(run())

    def test_cancel_during_schedule_load_does_not_crash_or_show_task_list(self):
        async def run():
            async def cancel_while_loading(_service_id):
                cancel_message = self.message(67890, "/cancel")
                await next(
                    item.callback
                    for item in self.admin_router.message.handlers
                    if item.callback.__name__ == "on_cancel_service_command"
                )(cancel_message)
                return {"Микшер": ["Алексей"]}

            self.context.load_service_task_assignments = AsyncMock(
                side_effect=cancel_while_loading
            )
            command = self.message(67890, "/service_contact sound")
            await self.admin_router.message.handlers[5].callback(command)
            service_callback = SimpleNamespace(
                data="service:service_contact:sound",
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )

            await self.callback_handler("on_service_selected")(
                service_callback
            )

            output = "\n".join(
                call.args[0]
                for call in service_callback.message.answer.await_args_list
                if call.args
            )
            self.assertIn("отменён во время загрузки", output)
            self.assertFalse(
                any(
                    call.kwargs.get("reply_markup")
                    for call in service_callback.message.answer.await_args_list
                )
            )

        asyncio.run(run())

    def test_service_sync_requires_service_admin_before_showing_services(self):
        async def run():
            command = self.message(12345, "/service_sync")
            handler = next(
                item.callback
                for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_service_sync"
            )

            await handler(command)

            self.assertIn(
                "нет прав администратора",
                command.answer.await_args.args[0].lower(),
            )
            self.assertEqual(self.callback_data_list(command), ["menu:start", "menu:start"])

        asyncio.run(run())

    def test_service_contact_links_same_first_name_users_to_schedule_names(self):
        async def run():
            self.context.load_service_task_assignments = AsyncMock(
                return_value={
                    "Микшер": ["Алексей Один", "Алексей Два"],
                }
            )
            task_handler = self.callback_handler("on_task_choice")
            person_handler = self.callback_handler("on_contact_person_choice")
            user_handler = next(
                handler.callback
                for handler in self.admin_router.message.handlers
                if handler.callback.__name__ == "on_users_shared"
            )
            confirm_handler = self.callback_handler(
                "on_shared_admin_confirmation"
            )

            for person_name, user_id, last_name in (
                ("Алексей Один", 30101, "One"),
                ("Алексей Два", 30202, "Two"),
            ):
                command = self.message(67890, "/service_contact sound")
                await self.admin_router.message.handlers[5].callback(command)
                task_button = command.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard[0][0]
                task_callback = SimpleNamespace(
                    data=task_button.callback_data,
                    from_user=SimpleNamespace(id=67890),
                    message=SimpleNamespace(
                        chat=SimpleNamespace(type="private"),
                        answer=AsyncMock(),
                    ),
                    answer=AsyncMock(),
                )
                await task_handler(task_callback)
                person_button = next(
                    button
                    for row in task_callback.message.answer.await_args.kwargs[
                        "reply_markup"
                    ].inline_keyboard
                    for button in row
                    if person_name in button.text
                )
                person_callback = SimpleNamespace(
                    data=person_button.callback_data,
                    from_user=SimpleNamespace(id=67890),
                    message=SimpleNamespace(
                        chat=SimpleNamespace(type="private"),
                        answer=AsyncMock(),
                    ),
                    answer=AsyncMock(),
                )
                await person_handler(person_callback)
                request_id = (
                    person_callback.message.answer.await_args.kwargs[
                        "reply_markup"
                    ].keyboard[0][0].request_users.request_id
                )
                shared = self.message(67890, None)
                shared.users_shared = SimpleNamespace(
                    request_id=request_id,
                    users=[
                        SimpleNamespace(
                            user_id=user_id,
                            first_name="Алексей",
                            last_name=last_name,
                            username=None,
                        )
                    ],
                )
                await user_handler(shared)
                confirm_button = shared.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard[0][0]
                confirmation = SimpleNamespace(
                    data=confirm_button.callback_data,
                    from_user=SimpleNamespace(id=67890),
                    message=SimpleNamespace(
                        chat=SimpleNamespace(type="private"),
                        answer=AsyncMock(),
                    ),
                    answer=AsyncMock(),
                )
                await confirm_handler(confirmation)

            contacts = [
                item
                for item in self.registry.list_responsible_contacts(
                    67890, "sound"
                )
                if item["task"] == "Микшер"
            ]
            self.assertEqual(
                {item["name"]: item["telegram_id"] for item in contacts},
                {"Алексей Один": 30101, "Алексей Два": 30202},
            )

        asyncio.run(run())

    def test_large_schedule_task_lists_are_paginated(self):
        async def run():
            assignments = {
                f"Задача {index:02}": [f"Ответственный {index:02}"]
                for index in range(25)
            }
            self.context.load_service_task_assignments = AsyncMock(
                return_value=assignments
            )
            contact_command = self.message(
                67890, "/service_contact sound"
            )
            await self.admin_router.message.handlers[5].callback(
                contact_command
            )
            contact_keyboard = contact_command.answer.await_args_list[-1].kwargs[
                "reply_markup"
            ]
            self.assertLessEqual(
                sum(len(row) for row in contact_keyboard.inline_keyboard), 6
            )
            next_page = next(
                button
                for row in contact_keyboard.inline_keyboard
                for button in row
                if button.callback_data.startswith("task_page:")
            )
            page_callback = SimpleNamespace(
                data=next_page.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_task_page")(page_callback)
            self.assertLessEqual(
                sum(
                    len(row)
                    for row in page_callback.message.answer.await_args.kwargs[
                        "reply_markup"
                    ].inline_keyboard
                ),
                6,
            )

            notify_command = self.message(67890, "/service_notify")
            await self.admin_router.message.handlers[6].callback(notify_command)
            service_callback = SimpleNamespace(
                data="service:service_notify:sound",
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(service_callback)
            menu = service_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            personal_button = next(
                button
                for row in menu.inline_keyboard
                for button in row
                if button.callback_data.startswith(
                    "notify_edit:personal:sound:"
                )
            )
            personal_callback = SimpleNamespace(
                data=personal_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler(
                "on_notification_setting_edit"
            )(personal_callback)
            self.assertEqual(
                self.context.load_service_task_assignments.await_args.args,
                ("sound",),
            )
            notify_keyboard = personal_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            self.assertLessEqual(
                sum(len(row) for row in notify_keyboard.inline_keyboard),
                6,
            )

        asyncio.run(run())

    def test_old_task_page_button_is_rejected_after_task_selection(self):
        async def run():
            assignments = {
                f"Задача {index:02}": [f"Ответственный {index:02}"]
                for index in range(11)
            }
            self.context.load_service_task_assignments = AsyncMock(
                return_value=assignments
            )
            command = self.message(67890, "/service_contact sound")
            await self.admin_router.message.handlers[5].callback(command)
            keyboard = command.answer.await_args_list[-1].kwargs["reply_markup"]
            task_button = next(
                button
                for row in keyboard.inline_keyboard
                for button in row
                if button.text.endswith("Задача 00")
            )
            old_page_button = next(
                button
                for row in keyboard.inline_keyboard
                for button in row
                if button.callback_data.startswith("task_page:")
            )

            task_callback = SimpleNamespace(
                data=task_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_task_choice")(task_callback)

            page_callback = SimpleNamespace(
                data=old_page_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_task_page")(page_callback)

            page_callback.message.answer.assert_not_awaited()
            self.assertIn("устарел", page_callback.answer.await_args.args[0])

        asyncio.run(run())

    def test_notification_setup_recovers_if_first_schedule_load_fails(self):
        async def run():
            self.context.load_service_task_assignments = AsyncMock(
                side_effect=[RuntimeError("temporary download failure"), {}]
            )
            handler = self.admin_router.message.handlers[6].callback
            command = self.message(67890, "/service_notify")
            await handler(command)
            service_callback = SimpleNamespace(
                data="service:service_notify:sound",
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(service_callback)
            menu = service_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            personal_button = next(
                button
                for row in menu.inline_keyboard
                for button in row
                if button.callback_data.startswith(
                    "notify_edit:personal:sound:"
                )
            )
            def make_personal_callback():
                return SimpleNamespace(
                    data=personal_button.callback_data,
                    from_user=SimpleNamespace(id=67890),
                    message=SimpleNamespace(
                        chat=SimpleNamespace(type="private"),
                        answer=AsyncMock(),
                    ),
                    answer=AsyncMock(),
                )

            failed_load = make_personal_callback()
            await self.callback_handler(
                "on_notification_setting_edit"
            )(failed_load)
            self.assertIn(
                "Не удалось прочитать файл графика",
                failed_load.message.answer.await_args.args[0],
            )

            retry = make_personal_callback()
            await self.callback_handler(
                "on_notification_setting_edit"
            )(retry)
            return_button = next(
                button
                for row in retry.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.text == "⬅️ К настройкам"
            )
            return_callback = SimpleNamespace(
                data=return_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_notify_task_choice")(
                return_callback
            )
            finish_button = next(
                button
                for row in return_callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.text == "✅ Завершить и сохранить"
            )
            finish_callback = SimpleNamespace(
                data=finish_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler(
                "on_notification_setting_finish"
            )(finish_callback)

            service = self.registry.get_service("sound")
            self.assertIsNone(service["group_template"])
            self.assertEqual(
                self.context.load_service_task_assignments.await_count, 2
            )

        asyncio.run(run())

    def test_service_chat_offers_disable_button_instead_of_command_syntax(self):
        async def run():
            self.registry.set_group_chat(
                67890, "sound", -100222, enabled=True
            )
            command = self.message(67890, "/service_chat")
            await self.admin_router.message.handlers[4].callback(command)
            service_button = await self.dialog_button(
                command,
                lambda button: button.callback_data
                == "service:service_chat:sound",
                67890,
            )
            service_callback = SimpleNamespace(
                data=service_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            service_handler = next(
                handler.callback
                for handler in self.admin_router.callback_query.handlers
                if handler.callback.__name__ == "on_service_selected"
            )
            await service_handler(service_callback)
            self.assertNotIn(
                "service:service_chat_disable:sound",
                self.callback_data_list(service_callback.message),
            )
            service_callback.data = "service:service_setup:sound"
            await service_handler(service_callback)
            action_keyboard = service_callback.message.answer.await_args.kwargs["reply_markup"]
            disable_button = next(
                button
                for row in action_keyboard.inline_keyboard
                for button in row
                if button.text == "⛔ Отключить служение"
            )
            disable_callback = SimpleNamespace(
                data=disable_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await service_handler(disable_callback)
            self.assertTrue(self.registry.get_service("sound")["enabled"])
            confirm = self.callback_data_list(disable_callback.message)[0]
            disable_callback.data = confirm
            await self.callback_handler("on_service_disable")(disable_callback)
            sound = self.registry.get_service("sound")
            self.assertFalse(sound["enabled"])
            self.assertEqual(sound["group_chat_id"], -100222)

        asyncio.run(run())

    def test_test_notify_selects_service_before_group_delivery(self):
        async def run():
            self.registry.set_group_chat(
                67890, "sound", -100333, enabled=True
            )
            context = SimpleNamespace(
                interaction_logger=MagicMock(),
                debug_logger=MagicMock(),
                admin_id=67890,
                group_chat_id=-100,
                service_registry=self.registry,
                bot=SimpleNamespace(send_message=AsyncMock()),
                prepare_service_test_previews=AsyncMock(),
            )
            dispatcher = SimpleNamespace(include_router=MagicMock())
            register(dispatcher, context)
            admin_router = dispatcher.include_router.call_args_list[0].args[0]

            test_handler = router.message.handlers[-1].callback
            command = self.message(67890, "/test_notify")
            await test_handler(command)
            selection = command.answer.await_args.kwargs["reply_markup"]
            service_button = await self.dialog_button(
                command,
                lambda button: button.callback_data
                == "service:test_notify:sound",
                67890,
                admin_router,
            )

            callback = SimpleNamespace(
                data=service_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            service_handler = next(
                handler.callback
                for handler in admin_router.callback_query.handlers
                if handler.callback.__name__ == "on_service_selected"
            )
            await service_handler(callback)

            context.bot.send_message.assert_not_awaited()
            action_keyboard = callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            group_button = next(
                button
                for row in action_keyboard.inline_keyboard
                for button in row
                if button.callback_data == "test_action:group:sound"
            )
            action_handler = next(
                handler.callback
                for handler in reversed(router.callback_query.handlers)
                if handler.callback.__name__ == "on_test_notify_action"
            )
            action_callback = SimpleNamespace(
                data=group_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await action_handler(action_callback)

            self.assertEqual(
                context.bot.send_message.await_args.args[0], -100333
            )
            self.assertIn(
                "ТЕСТ службы «Звук»",
                context.bot.send_message.await_args.args[1],
            )
            context.prepare_service_test_previews.assert_not_awaited()

        asyncio.run(run())

    def test_test_preview_formatting_error_is_reported_and_callback_answered(self):
        async def run():
            sound = self.registry.get_service("sound")
            context = SimpleNamespace(
                interaction_logger=MagicMock(),
                debug_logger=MagicMock(),
                admin_id=67890,
                service_registry=SimpleNamespace(
                    is_super_admin=lambda actor_id: actor_id == 67890,
                    list_services=MagicMock(return_value=[sound]),
                    get_service=MagicMock(return_value=sound),
                ),
                bot=SimpleNamespace(send_message=AsyncMock()),
                prepare_service_test_previews=AsyncMock(
                    side_effect=ValueError(
                        "Некорректный групповой шаблон служения «Звук»"
                    )
                ),
            )
            dispatcher = SimpleNamespace(include_router=MagicMock())
            register(dispatcher, context)
            command = self.message(67890, "/test_notify")
            await router.message.handlers[-1].callback(command)
            service_button = command.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard[0][0]
            service_callback = SimpleNamespace(
                data=service_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await next(
                item.callback
                for item in dispatcher.include_router.call_args_list[0]
                .args[0].callback_query.handlers
                if item.callback.__name__ == "on_service_selected"
            )(service_callback)
            preview_callback = SimpleNamespace(
                data="test_action:preview:sound",
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await next(
                item.callback
                for item in reversed(router.callback_query.handlers)
                if item.callback.__name__ == "on_test_notify_action"
            )(preview_callback)

            self.assertIn(
                "ValueError",
                preview_callback.message.answer.await_args.args[0],
            )
            preview_callback.answer.assert_awaited_once()
            context.bot.send_message.assert_not_awaited()

        asyncio.run(run())

    def test_service_admin_runs_delivery_check_for_own_service_only(self):
        async def run():
            self.registry.set_group_chat(67890, "sound", -200, enabled=True)
            self.registry.set_group_chat(67890, "books", -300, enabled=True)
            self.registry.add_service_admin(67890, "sound", 24680)
            self.registry.add_service_admin(67890, "books", 13579)
            self.context.prepare_service_test_previews = AsyncMock(
                return_value={
                    "sunday_date": date(2026, 11, 1),
                    "group_text": "Звук",
                    "personal_messages": [],
                    "issues": [],
                }
            )
            test_action = next(
                item.callback
                for item in reversed(router.callback_query.handlers)
                if item.callback.__name__ == "on_test_notify_action"
            )

            def callback(actor_id, data):
                return SimpleNamespace(
                    data=data,
                    from_user=SimpleNamespace(id=actor_id),
                    message=self.message(actor_id, ""),
                    answer=AsyncMock(),
                )

            opened = callback(24680, "service:test_notify:sound")
            await self.callback_handler("on_service_selected")(opened)
            markup = opened.message.answer.await_args.kwargs["reply_markup"]
            self.assertEqual(
                [b.callback_data for row in markup.inline_keyboard for b in row],
                ["test_action:group:sound", "test_action:preview:sound",
                 "service:service_chat:sound"],
            )

            await test_action(callback(24680, "test_action:preview:sound"))
            self.context.prepare_service_test_previews.assert_awaited_once_with(
                "sound"
            )
            self.assertEqual(
                self.context.bot.send_message.await_args.args[0], 24680
            )
            self.context.bot.send_message.reset_mock()
            await test_action(callback(24680, "test_action:group:sound"))
            self.assertEqual(
                self.context.bot.send_message.await_args.args[0], -200
            )

            # Админ другого служения не запускает ни одну проверку.
            self.context.bot.send_message.reset_mock()
            self.context.prepare_service_test_previews.reset_mock()
            denied = callback(13579, "service:test_notify:sound")
            await self.callback_handler("on_service_selected")(denied)
            self.assertIn(
                "только администратору",
                denied.message.answer.await_args.args[0],
            )
            self.assertEqual(
                self.callback_data_list(denied.message), ["menu:start", "menu:start"]
            )
            for action in ("group", "preview"):
                foreign = callback(13579, f"test_action:{action}:sound")
                await test_action(foreign)
                foreign.message.answer.assert_not_awaited()
                self.assertIn(
                    "только администратору", foreign.answer.await_args.args[0]
                )
            self.context.bot.send_message.assert_not_awaited()
            self.context.prepare_service_test_previews.assert_not_awaited()

        asyncio.run(run())

    def test_management_commands_are_silent_outside_private_chat(self):
        async def run():
            message = self.message(
                67890, "/service_admin_add sound 12345", chat_type="group"
            )
            await self.admin_router.message.handlers[2].callback(message)

            message.answer.assert_not_awaited()
            self.assertEqual(self.registry.list_service_admins("sound"), [])

        asyncio.run(run())

    def test_management_commands_report_unavailable_registry(self):
        async def run():
            context = SimpleNamespace(
                interaction_logger=MagicMock(),
                debug_logger=MagicMock(),
                service_registry=None,
            )
            dispatcher = SimpleNamespace(include_router=MagicMock())
            register(dispatcher, context)
            admin_router = dispatcher.include_router.call_args_list[0].args[0]

            for handler_index, command in (
                (0, "/services"),
                (2, "/service_admin_add sound 12345"),
            ):
                message = self.message(67890, command)
                await admin_router.message.handlers[handler_index].callback(
                    message
                )
                self.assertIn(
                    "реестр настроек служений недоступен",
                    message.answer.await_args.args[0].lower(),
                )

        asyncio.run(run())

    def test_service_settings_screen_stays_compact_with_many_contacts(self):
        async def run():
            for index in range(60):
                self.registry.set_responsible_contact(
                    67890,
                    "sound",
                    "Микшер",
                    f"Ответственный {index} " + "И" * 90,
                    10000 + index,
                )
            message = self.message(67890, "/service_settings sound")

            await self.admin_router.message.handlers[1].callback(message)

            chunks = [
                call.args[0] for call in message.answer.await_args_list
                if call.args[0] != NAV_HINT
            ]
            self.assertEqual(len(chunks), 1)
            self.assertTrue(
                all(len(chunk.encode("utf-16-le")) // 2 <= 500 for chunk in chunks)
            )
            self.assertEqual(chunks, ["<b>📋 ЗВУК · 🔴 выключено</b>"])
            self.assertNotIn("Ответственный 59", "".join(chunks))

        asyncio.run(run())

    def test_settings_group_contacts_by_task(self):
        async def run():
            self.registry.set_responsible_contact(
                67890, "sound", "Ведущий", "Аркадий", 718343838, "arkady"
            )
            self.registry.set_responsible_contact(
                67890, "sound", "Ведущий", "Евгений", 306139797, "evgen"
            )
            self.registry.set_responsible_contact(
                67890, "sound", "Проповедник", "Денис", 801625873, "denis"
            )
            self.context.load_service_task_assignments = AsyncMock(
                return_value={
                    "Ведущий": ["Аркадий", "Евгений"],
                    "Проповедник": ["Денис"],
                }
            )
            message = self.message(67890, "/service_contact sound")

            await self.admin_router.message.handlers[5].callback(message)
            task_button = next(
                button
                for row in message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith("task:service_contact:")
                and button.text.endswith("Ведущий")
            )
            callback = SimpleNamespace(
                data=task_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, "task selection"),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_task_choice")(callback)
            text = callback.message.answer.await_args.args[0]
            self.assertIn("Ведущий", text)
            self.assertIn("Привязано 2 из 2", text)
            self.assertTrue(
                any(
                    button.text.endswith("Аркадий · @arkady")
                    for row in callback.message.answer.await_args.kwargs[
                        "reply_markup"
                    ].inline_keyboard
                    for button in row
                )
            )
            for user_id in ("718343838", "306139797"):
                self.assertNotIn(user_id, text)

        asyncio.run(run())

    def test_service_listing_uses_only_readable_russian_labels(self):
        async def run():
            message = self.message(67890, "/services")
            await self.admin_router.message.handlers[0].callback(message)

            assembly = await self.dialog_button(
                message,
                lambda button: button.callback_data
                == "service:service_settings:assembly",
                67890,
            )
            broadcast = await self.dialog_button(
                message,
                lambda button: button.callback_data
                == "service:service_settings:broadcast",
                67890,
            )
            self.assertTrue(assembly.text.endswith("СОБРАНИЕ"))
            self.assertTrue(broadcast.text.endswith("ТРАНСЛЯЦИЯ И СЛАЙДЫ"))

        asyncio.run(run())

    def test_settings_command_without_arguments_offers_multiple_services(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 12345)
            self.registry.add_service_admin(67890, "books", 12345)
            message = self.message(12345, "/service_settings")

            await self.admin_router.message.handlers[1].callback(message)

            message.answer.assert_awaited_once()
            text = message.answer.await_args.args[0]
            keyboard = message.answer.await_args.kwargs["reply_markup"]
            buttons = [
                button
                for row in keyboard.inline_keyboard
                for button in row
            ]
            self.assertIn("Выберите служение", text)
            self.assertEqual(
                [button.callback_data for button in buttons],
                ["service:service_settings:sound", "service:service_settings:books"],
            )

            callback = SimpleNamespace(
                data=buttons[0].callback_data,
                from_user=SimpleNamespace(id=12345),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(callback)
            self.assertIn(
                "ЗВУК",
                callback.message.answer.await_args.args[0],
            )
            callback.answer.assert_awaited_once()

        asyncio.run(run())

    def test_service_selection_lists_match_services_command_layout(self):
        async def run():
            command_handlers = {
                item.callback.__name__: item.callback
                for item in self.admin_router.message.handlers
            }
            expected_ids = [
                ["assembly"],
                ["broadcast"],
                ["kitchen", "sound"],
                ["order", "office_cleaning"],
                ["books", "children"],
            ]
            for command_name, operation in (
                ("/service_settings", "service_settings"),
                ("/service_contact", "service_contact"),
                ("/service_notify", "service_notify"),
                ("/service_chat", "service_chat"),
            ):
                message = self.message(67890, command_name)
                handler_name = {
                    "service_settings": "on_service_settings",
                    "service_contact": "on_service_contact",
                    "service_notify": "on_service_notify",
                    "service_chat": "on_service_chat",
                }[operation]
                await command_handlers[handler_name](message)

                rows = message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                self.assertEqual(
                    [
                        [
                            button.callback_data.rsplit(":", 1)[-1]
                            for button in row
                        ]
                        for row in rows
                    ],
                    expected_ids,
                    operation,
                )

            services_message = self.message(67890, "/services")
            await command_handlers["on_services"](services_message)
            services_rows = services_message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard
            self.assertEqual(
                [
                    [
                        button.callback_data.rsplit(":", 1)[-1]
                        for button in row
                    ]
                    for row in services_rows
                ],
                expected_ids,
            )

        asyncio.run(run())

    def test_service_selector_paginates_six_buttons_plus_bottom_navigation(self):
        async def run():
            services = [
                {
                    "id": f"service_{index}",
                    "name": f"Служение {index}",
                    "enabled": index % 2 == 0,
                }
                for index in range(9)
            ]
            message = self.message(67890, "/service_settings")
            with patch.object(
                self.registry, "list_services", return_value=services
            ):
                await next(
                    item.callback
                    for item in self.admin_router.message.handlers
                    if item.callback.__name__ == "on_service_settings"
                )(message)

            rows = message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard
            self.assertEqual([len(row) for row in rows], [3, 3, 1])
            self.assertTrue(rows[-1][0].text.endswith("➡️"))
            self.assertEqual(
                sum(len(row) for row in rows),
                7,
            )

        asyncio.run(run())

    def test_admin_add_command_without_parameters_guides_user_through_flow(self):
        async def run():
            message = self.message(67890, "/service_admin_add")
            await self.admin_router.message.handlers[2].callback(message)

            keyboard = message.answer.await_args.kwargs["reply_markup"]
            button = keyboard.inline_keyboard[0][0]
            self.assertEqual(button.text, "🟢 СОБРАНИЕ")
            callback = SimpleNamespace(
                data=button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(callback)
            self.assertIn("выберите пользователя", callback.message.answer.await_args.args[0])
            keyboard = callback.message.answer.await_args.kwargs["reply_markup"]
            request = keyboard.keyboard[0][0].request_users
            self.assertEqual(request.max_quantity, 1)
            self.assertFalse(request.user_is_bot)

            self.assertEqual(self.registry.list_service_admins("assembly"), [])

        asyncio.run(run())

    def test_admin_can_add_self_by_entering_id_and_username(self):
        async def run():
            command = self.message(67890, "/service_admin_add")
            await self.admin_router.message.handlers[2].callback(command)
            service_button = await self.dialog_button(
                command,
                lambda button: button.callback_data
                == "service:service_admin_add:assembly",
                67890,
            )
            service_callback = SimpleNamespace(
                data=service_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(
                service_callback
            )
            staged_input = next(
                item.callback
                for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_service_parameter"
            )
            manual_input = self.message(67890, "67890 @self_admin")
            await staged_input(manual_input)
            confirmation = manual_input.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard[0][0]
            callback = SimpleNamespace(
                data=confirmation.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )

            await self.callback_handler("on_shared_admin_confirmation")(
                callback
            )

            self.assertEqual(
                self.registry.list_service_admin_details("assembly"),
                [{"telegram_id": 67890, "username": "self_admin"}],
            )

        asyncio.run(run())

    def test_direct_admin_add_requires_explicit_confirmation(self):
        async def run():
            self.context.app_menu = AsyncMock()
            message = self.message(
                67890, "/service_admin_add sound 12345 @target_user"
            )

            await self.admin_router.message.handlers[2].callback(message)

            self.assertEqual(self.registry.list_service_admins("sound"), [])
            self.assertIn(
                "target_user",
                message.answer.await_args.args[0],
            )
            button = message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard[0][0]
            callback = SimpleNamespace(
                data=button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )

            await self.callback_handler("on_shared_admin_confirmation")(
                callback
            )

            self.context.app_menu.sync.assert_awaited_once_with(12345, removed=False)
            self.assertEqual(
                self.registry.list_service_admin_details("sound"),
                [{"telegram_id": 12345, "username": "target_user"}],
            )

        asyncio.run(run())

    def test_services_listing_separates_services_and_shows_admin_usernames(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 12345, "sound_admin")
            self.registry.add_service_admin(67890, "books", 12345, "sound_admin")
            message = self.message(67890, "/services")

            await self.admin_router.message.handlers[0].callback(message)

            result = "\n".join(
                call.args[0] for call in message.answer.await_args_list
            )
            self.assertNotIn("12345", result)
            sound_button = await self.dialog_button(
                message,
                lambda button: button.callback_data
                == "service:service_settings:sound",
                67890,
            )
            slides_button = await self.dialog_button(
                message,
                lambda button: button.callback_data
                == "service:service_settings:books",
                67890,
            )
            self.assertTrue(sound_button.text.endswith("ЗВУК"))
            self.assertTrue(slides_button.text.endswith("КНИГИ"))
            self.assertTrue(self.registry.is_service_admin(12345, "sound"))
            self.assertTrue(self.registry.is_service_admin(12345, "books"))

        asyncio.run(run())

    def test_contact_manual_input_cancel_and_confirm_return_to_contact_list(self):
        async def run():
            self.context.load_service_task_assignments = AsyncMock(
                return_value={"Микшер": ["Алексей", "Иван"]}
            )
            command = self.message(67890, "/service_contact sound")
            await self.admin_router.message.handlers[5].callback(command)
            task_button = command.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard[0][0]
            task_callback = SimpleNamespace(
                data=task_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_task_choice")(task_callback)
            person_button = task_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard[0][0]
            person_callback = SimpleNamespace(
                data=person_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_contact_person_choice")(
                person_callback
            )
            staged_input = next(
                item.callback
                for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_service_parameter"
            )

            async def enter_user_and_finish(action):
                manual_message = self.message(
                    67890, "33333 @manual_user"
                )
                await staged_input(manual_message)
                button = manual_message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard[0][1 if action == "cancel" else 0]
                callback = SimpleNamespace(
                    data=button.callback_data,
                    from_user=SimpleNamespace(id=67890),
                    message=SimpleNamespace(
                        chat=SimpleNamespace(type="private"),
                        answer=AsyncMock(),
                    ),
                    answer=AsyncMock(),
                )
                await self.callback_handler(
                    "on_shared_admin_confirmation"
                )(callback)
                return callback, manual_message

            cancelled, _ = await enter_user_and_finish("cancel")
            self.assertIn(
                "Назначение отменено",
                cancelled.message.answer.await_args_list[0].args[0],
            )
            list_markup = cancelled.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            self.assertTrue(
                any(
                    button.text == "⬅️ К задачам"
                    for row in list_markup.inline_keyboard
                    for button in row
                )
            )

            person_button = list_markup.inline_keyboard[1][0]
            person_callback = SimpleNamespace(
                data=person_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_contact_person_choice")(
                person_callback
            )
            confirmed, _ = await enter_user_and_finish("confirm")
            self.assertEqual(
                self.registry.get_responsible_contact(
                    "sound", "Микшер", "Иван"
                ),
                {"telegram_id": 33333, "username": "manual_user"},
            )
            self.assertIn(
                "Ответственный «Иван»",
                confirmed.message.answer.await_args.args[0],
            )
            list_markup = confirmed.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            self.assertEqual(
                [
                    button.text
                    for row in list_markup.inline_keyboard
                    for button in row
                ],
                [
                    "⚪ Алексей · не привязан",
                    "✅ Иван · @manual_user",
                    "⬅️ К задачам",
                ],
            )
            next_person = list_markup.inline_keyboard[0][0]
            next_person_callback = SimpleNamespace(
                data=next_person.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_contact_person_choice")(
                next_person_callback
            )
            self.assertIn(
                "для имени «Алексей»",
                next_person_callback.message.answer.await_args.args[0],
            )

        asyncio.run(run())

    def test_contact_navigation_returns_to_tasks_then_service_picker(self):
        async def run():
            self.context.load_service_task_assignments = AsyncMock(
                return_value={"Микшер": ["Алексей"]}
            )
            command = self.message(67890, "/service_contact sound")
            await self.admin_router.message.handlers[5].callback(command)
            task_button = command.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard[0][0]
            task_callback = SimpleNamespace(
                data=task_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_task_choice")(task_callback)

            return_to_tasks = task_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard[-1][0]
            tasks_callback = SimpleNamespace(
                data=return_to_tasks.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_contact_navigation")(
                tasks_callback
            )
            task_markup = tasks_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            service_picker_button = task_markup.inline_keyboard[-1][0]
            services_callback = SimpleNamespace(
                data=service_picker_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    from_user=SimpleNamespace(id=99999),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_contact_navigation")(
                services_callback
            )
            self.assertIn(
                "Выберите служение",
                services_callback.message.answer.await_args.args[0],
            )
            service_picker = services_callback.message.answer.await_args.kwargs[
                "reply_markup"
            ]
            self.assertTrue(
                any(
                    button.callback_data.startswith(
                        "service:service_contact:"
                    )
                    for row in service_picker.inline_keyboard
                    for button in row
                )
            )

        asyncio.run(run())

    def test_old_chat_picker_response_is_rejected_after_handler_restart(self):
        async def run():
            first_command = self.message(67890, "/service_chat sound")
            await self.admin_router.message.handlers[4].callback(first_command)
            old_request_id = (
                first_command.answer.await_args.kwargs["reply_markup"]
                .keyboard[0][0].request_chat.request_id
            )

            new_dispatcher = SimpleNamespace(include_router=MagicMock())
            register(new_dispatcher, self.context)
            new_admin_router = (
                new_dispatcher.include_router.call_args_list[0].args[0]
            )
            new_command = self.message(67890, "/service_chat children")
            await new_admin_router.message.handlers[4].callback(new_command)
            new_request_id = (
                new_command.answer.await_args.kwargs["reply_markup"]
                .keyboard[0][0].request_chat.request_id
            )
            self.assertNotEqual(old_request_id, new_request_id)

            stale_response = self.message(67890, None)
            stale_response.chat_shared = SimpleNamespace(
                request_id=old_request_id,
                chat_id=-1009911,
                title="Старый выбор",
                username=None,
            )
            await new_admin_router.message.handlers[10].callback(stale_response)

            self.assertIn("не соответствует активному запросу", stale_response.answer.await_args.args[0])
            self.assertIsNone(self.registry.get_service("sound")["group_chat_id"])
            self.assertIsNone(self.registry.get_service("children")["group_chat_id"])

        asyncio.run(run())

    def test_staged_input_filter_does_not_consume_commands(self):
        async def run():
            handler = next(
                handler
                for handler in self.admin_router.message.handlers
                if handler.callback.__name__ == "on_service_parameter"
            )
            filter_object = handler.filters[0]

            command_matches = await filter_object.call(
                value=self.message(67890, "/test_notify")
            )
            text_matches = await filter_object.call(
                value=self.message(67890, "some staged input")
            )

            self.assertFalse(command_matches)
            self.assertTrue(text_matches)

        asyncio.run(run())

    def test_switching_management_commands_clears_old_staged_input(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)
            remove = self.message(67890, "/service_admin_remove sound")
            await self.admin_router.message.handlers[3].callback(remove)
            settings = self.message(67890, "/service_settings sound")
            await self.admin_router.message.handlers[1].callback(settings)
            staged_input = next(
                handler.callback
                for handler in self.admin_router.message.handlers
                if handler.callback.__name__ == "on_service_parameter"
            )
            numeric_text = self.message(67890, "24680")

            await staged_input(numeric_text)

            self.assertEqual(self.registry.list_service_admins("sound"), [24680])
            numeric_text.answer.assert_not_awaited()

        asyncio.run(run())

    def test_back_to_services_reports_registry_read_errors(self):
        async def run():
            self.context.service_registry = SimpleNamespace(
                is_super_admin=MagicMock(
                    side_effect=sqlite3.OperationalError("database unavailable")
                )
            )
            callback = SimpleNamespace(
                data="service:back_to_services:list",
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )

            await self.callback_handler("on_service_selected")(callback)

            self.assertEqual(
                callback.message.answer.await_args.args[0],
                "<b>Не удалось прочитать реестр служений.</b>",
            )
            callback.answer.assert_awaited_once()
            self.context.debug_logger.exception.assert_called()

        asyncio.run(run())

    def test_shared_user_is_confirmed_before_becoming_service_admin(self):
        async def run():
            command = self.message(67890, "/service_admin_add")
            await self.admin_router.message.handlers[2].callback(command)
            service_keyboard = command.answer.await_args.kwargs["reply_markup"]
            assembly_button = service_keyboard.inline_keyboard[0][0]
            selected_service_message = self.message(
                67890, "service selection", chat_type="private"
            )
            service_callback = SimpleNamespace(
                data=assembly_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=selected_service_message,
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(service_callback)

            user_keyboard = selected_service_message.answer.await_args.kwargs[
                "reply_markup"
            ]
            request_id = user_keyboard.keyboard[0][0].request_users.request_id
            share_message = self.message(67890, None)
            share_message.users_shared = SimpleNamespace(
                request_id=request_id,
                users=[
                    SimpleNamespace(
                        user_id=24680,
                        first_name="Анна",
                        username="candidate",
                    )
                ],
            )
            await self.admin_router.message.handlers[9].callback(
                share_message
            )
            self.assertEqual(self.registry.list_service_admins("assembly"), [])
            confirmation = share_message.answer.await_args.kwargs["reply_markup"]
            confirm_button = confirmation.inline_keyboard[0][0]
            self.assertIn("Анна", share_message.answer.await_args.args[0])
            self.assertIn("@candidate", share_message.answer.await_args.args[0])

            admin_callback = SimpleNamespace(
                data=confirm_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler(
                "on_shared_admin_confirmation"
            )(admin_callback)
            self.assertEqual(
                self.registry.list_service_admins("assembly"), [24680]
            )
            self.assertNotIn(
                "24680",
                admin_callback.message.answer.await_args.args[0],
            )

        asyncio.run(run())

    def test_shared_group_chat_is_saved_and_service_can_be_disabled(self):
        async def run():
            command = self.message(67890, "/service_chat broadcast")
            await self.admin_router.message.handlers[4].callback(command)
            keyboard = command.answer.await_args.kwargs["reply_markup"]
            request = keyboard.keyboard[0][0].request_chat
            self.assertFalse(request.chat_is_channel)
            self.assertTrue(request.bot_is_member)

            shared_chat = self.message(67890, None)
            shared_chat.chat_shared = SimpleNamespace(
                request_id=request.request_id,
                chat_id=-1002233,
                title="Трансляция",
                username=None,
            )
            await self.admin_router.message.handlers[10].callback(shared_chat)
            broadcast = self.registry.get_service("broadcast")
            self.assertEqual(broadcast["group_chat_id"], -1002233)
            self.assertTrue(broadcast["enabled"])
            self.assertIn(
                "-1002233",
                shared_chat.answer.await_args_list[0].args[0],
            )
            self.assertIn("<code>/here broadcast</code>", shared_chat.answer.await_args_list[0].args[0])

            disable = self.message(67890, "/service_chat broadcast off")
            await self.admin_router.message.handlers[4].callback(disable)
            self.assertTrue(self.registry.get_service("broadcast")["enabled"])
            confirmation = SimpleNamespace(
                data=self.callback_data_list(disable)[0],
                from_user=SimpleNamespace(id=67890),
                message=disable, answer=AsyncMock(),
            )
            await self.callback_handler("on_service_disable")(confirmation)
            broadcast = self.registry.get_service("broadcast")
            self.assertEqual(broadcast["group_chat_id"], -1002233)
            self.assertFalse(broadcast["enabled"])

        asyncio.run(run())

    def test_settings_message_has_next_action_button(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)
            self.registry.set_notification_settings(
                24680,
                "sound",
                reminder_days=1,
                reminder_time="16:00",
                group_template="Сохранённый групповой текст",
                personal_templates={"Микшер": "Сохранённый личный текст"},
            )
            selection_message = self.message(
                67890, "/service_settings sound"
            )
            await self.admin_router.message.handlers[1].callback(
                selection_message
            )
            keyboard = selection_message.answer.await_args.kwargs["reply_markup"]
            edit_button = next(
                button for row in keyboard.inline_keyboard for button in row
                if button.callback_data == "svc_tasks:open:sound"
            )
            self.assertEqual(
                edit_button.callback_data, "svc_tasks:open:sound"
            )
            self.assertEqual(
                selection_message.answer.await_args.args[0],
                "<b>📋 ЗВУК · 🔴 выключено</b>",
            )
            settings_response = await self.open_service_setup()
            self.assertIn("⏰ Напоминания групп · 🟢 1", settings_response)
            self.assertIn(
                "⚠️ Отправка не выполняется: служение выключено",
                settings_response,
            )
            self.assertIn("в 16:00", settings_response)
            self.assertIn("Шаблон по умолчанию · 🟢 свой", settings_response)
            self.assertIn("Личные шаблоны · 🟢 1", settings_response)
            self.assertNotIn("Сохранённый групповой текст", settings_response)
            self.assertFalse(settings_response.startswith("✅"))

            callback = SimpleNamespace(
                data=edit_button.callback_data,
                from_user=SimpleNamespace(id=24680),
                message=SimpleNamespace(
                    chat=SimpleNamespace(type="private"),
                    answer=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_tasks")(callback)
            task_card = await self._click(
                callback.message, lambda button: button.text == "🟢 звук",
                actor_id=24680,
            )
            callback = await self._click(
                task_card.message,
                lambda button: button.text == "⏰ Тексты",
                actor_id=24680,
            )
            menu = callback.message.answer.await_args.kwargs["reply_markup"]
            self.assertIn(
                "ℹ️ выберите, что изменить",
                callback.message.answer.await_args.args[0].lower(),
            )
            self.assertIn(
                next(
                    button.callback_data
                    for row in menu.inline_keyboard
                    for button in row
                    if button.text.startswith("⏰ Напоминания")
                ),
                [
                    button.callback_data
                    for row in menu.inline_keyboard
                    for button in row
                ],
            )

        asyncio.run(run())

    def message_handler(self, name):
        return next(
            handler.callback
            for handler in self.admin_router.message.handlers
            if handler.callback.__name__ == name
        )

    def start_message(self, actor_id):
        message = self.message(actor_id, "/start")
        message.from_user.first_name = "Анна"
        return message

    @staticmethod
    def callback_data_list(message):
        markup = message.answer.await_args.kwargs.get("reply_markup")
        if markup is None:
            return []
        return [
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
        ]

    def test_team_web_entries_in_private_start_and_graph(self):
        async def run():
            self.context.report_url = "https://example.org/reports/"
            self.context.team_enabled = True
            message = self.start_message(67890)
            await self.message_handler("on_start")(message)
            buttons = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            team, = [b for row in buttons for b in row if b.text == "👥 Команда"]
            self.assertIn("/reports/team?", team.web_app.url)
            self.assertIn("scope=all", team.web_app.url)
            disabled = self.message(67890, "")
            await self.callback_handler("on_readiness")(SimpleNamespace(
                data="rdy:month:sound", from_user=SimpleNamespace(id=67890),
                message=disabled, answer=AsyncMock(),
            ))
            fallback = disabled.answer.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertFalse(any(b.web_app for row in fallback for b in row))
            self.assertIn("✏️ Изменить", [b.text for row in fallback for b in row])
            self.registry.set_service_enabled(67890, "sound", True)
            graph = self.message(67890, "")
            graph.message_id = 111
            graph.answer.return_value = SimpleNamespace(message_id=112)
            await self.callback_handler("on_readiness")(SimpleNamespace(
                data="rdy:month:sound", from_user=SimpleNamespace(id=67890),
                message=graph, answer=AsyncMock(),
            ))
            rows = graph.answer.await_args.kwargs["reply_markup"].inline_keyboard
            row, = [row for row in rows if any(b.text == "👥 Команда" for b in row)]
            self.assertEqual([b.text for b in row], ["⚙️ Параметры графика", "👥 Команда"])
            self.assertEqual(rows[1][0].text, "🌐 Редактирование графика")
            self.assertEqual(row[0].web_app.url, rows[1][0].web_app.url + "&panel=settings")
            self.assertEqual(rows[1][0].web_app.url, row[1].web_app.url.replace("/team?", "/editor?") + "&team=1")
            self.assertEqual([b.text for r in rows[3:5] for b in r],
                             ["🗳 Опрос", "🧮 Авто", "📥 Yandex", "📤 Отправить"])

        asyncio.run(run())

    def test_start_for_super_admin_shows_all_sections(self):
        async def run():
            message = self.start_message(67890)
            await self.message_handler("on_start")(message)

            self.assertIn(
                "супер-администратор", message.answer.await_args.args[0]
            )
            self.assertEqual(
                self.callback_data_list(message),
                [
                    "menu:service_settings",
                    "menu:service_notify",
                    "menu:service_contact",
                    "menu:service_admins",
                    "menu:system_info",
                ],
            )

        asyncio.run(run())

    def test_start_for_service_admin_lists_only_own_sections(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)
            message = self.start_message(24680)
            await self.message_handler("on_start")(message)

            text = message.answer.await_args.args[0]
            self.assertIn("администратор служений: ЗВУК", text)
            # Всё по служению, кроме назначения админов.
            self.assertEqual(
                self.callback_data_list(message),
                ["menu:service_settings", "menu:service_notify",
                 "menu:service_contact"],
            )

        asyncio.run(run())

    def test_single_service_opens_from_start_and_services_with_bottom_navigation(self):
        async def run():
            actor_id = 24680
            self.registry.add_service_admin(67890, "kitchen", actor_id)
            self.registry.set_group_chat(67890, "kitchen", -200, enabled=True)
            start = self.start_message(actor_id)
            await self.message_handler("on_start")(start)
            buttons = {
                b.callback_data: b.text
                for row in start.answer.await_args.kwargs["reply_markup"].inline_keyboard
                for b in row
            }
            self.assertEqual(buttons["menu:service_settings"], "📋 Кухня")
            self.assertEqual(buttons["menu:service_contact"], "👥 Команда")

            def check_card(message):
                sent = message.answer.await_args
                self.assertEqual(sent.args[0], "<b>📋 КУХНЯ · 🟢 включено</b>")
                rows = sent.kwargs["reply_markup"].inline_keyboard
                self.assertEqual([[b.text for b in row] for row in rows], [
                    ["👥 Команда", "📅 График"],
                    ["📋 Задачи", "🔔 Напомнить"],
                    ["⚙️ Настройки", "? Справка"],
                ])

            callback = SimpleNamespace(
                data="menu:service_settings", from_user=start.from_user,
                message=self.message(actor_id, ""), answer=AsyncMock(),
            )
            await self.callback_handler("on_start_menu")(callback)
            check_card(callback.message)
            hint = callback.message.answer.await_args_list[0]
            self.assertEqual(hint.args[0], NAV_HINT)
            self.assertIn(NAV_HOME_TEXT, [b.text for b in hint.kwargs["reply_markup"].keyboard[0]])
            home = self.message(actor_id, NAV_HOME_TEXT)
            await self.message_handler("on_nav_button")(home)
            self.assertIn("menu:service_settings", self.callback_data_list(home))

            for name in ("services", "service_settings"):
                command = self.message(actor_id, f"/{name}")
                await self.message_handler(f"on_{name}")(command)
                check_card(command)
            callback.data = "service:service_help:kitchen"
            callback.message = self.message(actor_id, "")
            await self.callback_handler("on_service_selected")(callback)
            self.assertNotIn("К списку служений", callback.message.answer.await_args.args[0])

        asyncio.run(run())

    def test_services_recheck_access_when_entering_and_returning_to_list(self):
        async def run():
            actor_id = 24680
            self.registry.add_service_admin(67890, "kitchen", actor_id)
            start = self.start_message(actor_id)
            await self.message_handler("on_start")(start)

            async def press(data):
                callback = SimpleNamespace(
                    data=data, from_user=start.from_user,
                    message=self.message(actor_id, ""), answer=AsyncMock(),
                )
                handler = "on_start_menu" if data.startswith("menu:") else "on_service_selected"
                await self.callback_handler(handler)(callback)
                return callback.message

            self.registry.add_service_admin(67890, "sound", actor_id)
            choices = await press("menu:service_settings")
            self.assertEqual(self.callback_data_list(choices), [
                "service:service_settings:kitchen", "service:service_settings:sound",
            ])
            card = await press("service:service_settings:kitchen")
            self.assertEqual(self.callback_data_list(card)[-1], "service:back_to_services:list")
            self.registry.remove_service_admin(67890, "kitchen", actor_id)
            direct = await press("service:back_to_services:list")
            self.assertEqual(direct.answer.await_args.args[0], "<b>📋 ЗВУК · 🔴 выключено</b>")
            self.assertNotIn("service:back_to_services:list", self.callback_data_list(direct))
            self.registry.remove_service_admin(67890, "sound", actor_id)
            for data in ("menu:service_settings", "service:back_to_services:list"):
                denied = await press(data)
                self.assertIn("не назначены администратором", denied.answer.await_args.args[0])
                self.assertEqual(self.callback_data_list(denied), [])

        asyncio.run(run())

    def test_start_for_linked_user_offers_personal_notifications(self):
        async def run():
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Алексей", 4321
            )
            message = self.start_message(4321)
            await self.message_handler("on_start")(message)

            self.assertEqual(
                self.callback_data_list(message),
                ["menu:my_schedule", "menu:my_month", "menu:my_notifications"],
            )
            text = message.answer.await_args.args[0]
            self.assertIn("Личные напоминания выключены: ЗВУК", text)
            self.assertIn("/my_notifications", text)
            self.registry.set_user_notifications_enabled(4321, "sound", True)
            again = self.start_message(4321)
            await self.message_handler("on_start")(again)
            self.assertIn(
                "Личные напоминания включены", again.answer.await_args.args[0]
            )

        asyncio.run(run())

    def test_start_for_unlinked_user_shows_telegram_id(self):
        async def run():
            message = self.start_message(5555)
            await self.message_handler("on_start")(message)

            text = message.answer.await_args.args[0]
            self.assertIn("<code>5555</code>", text)
            self.assertNotIn("/services", text)
            self.assertEqual(self.callback_data_list(message), [])

        asyncio.run(run())

    def test_start_opens_assembly_for_delegate(self):
        self.context.team_enabled = True
        self.context.report_url = "https://example.org/reports/"
        message = self.start_message(5555)
        with patch("bot.assembly.allowed", return_value={"Проповедь"}), patch(
            "bot.handlers.datetime", wraps=datetime,
        ) as clock:
            clock.now.return_value = datetime(2027, 2, 1, tzinfo=self.context.timezone)
            asyncio.run(self.message_handler("on_start")(message))
        link = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertIn("График · Собрание", link.text)
        self.assertEqual(link.web_app.url, self.context.report_url + "editor?service=assembly&month=2027-02")

    def test_start_survives_assembly_lookup_failure(self):
        self.context.team_enabled = True
        self.context.report_url = "https://example.org/reports/"
        message = self.start_message(5555)
        with patch("bot.assembly.allowed", side_effect=sqlite3.OperationalError("locked")) as lookup:
            asyncio.run(self.message_handler("on_start")(message))
        lookup.assert_called_once()
        self.assertIn("<code>5555</code>", message.answer.await_args.args[0])
        self.assertNotIn("График · Собрание", str(message.answer.await_args.kwargs))

    def test_start_menu_button_opens_service_selection(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)
            callback = SimpleNamespace(
                data="menu:service_notify",
                from_user=SimpleNamespace(id=24680),
                message=self.message(24680, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_start_menu")(callback)

            self.assertIn(
                "Выберите служение для настройки уведомлений",
                callback.message.answer.await_args.args[0],
            )
            self.assertIn(
                "service:service_notify:sound",
                self.callback_data_list(callback.message),
            )

        asyncio.run(run())

    def system_info_fixture(self):
        return {
            "environment": "test", "host": "test-host", "operating_system": "Debian",
            "build_sha": "b" * 40, "installed_sha": "b" * 40,
            "started_at": "2026-12-16T10:00:00+00:00",
            "installed_at": "2026-12-16T10:01:00+00:00",
            "history": [{"sha": "b" * 40, "installed_at": "2026-12-16T10:01:00+00:00"}],
            "release": {"repository": "albazrov/reminder_bot", "sha": "b" * 40, "branch": "test", "pr": 165, "issues": [162]},
        }

    def test_app_menu_is_automatic_and_old_buttons_cannot_change_it(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)
            self.context.app_menu = AsyncMock()
            self.context.system_info = SimpleNamespace(snapshot=MagicMock(return_value=self.system_info_fixture()))
            callback = SimpleNamespace(data="menu:system_info", from_user=SimpleNamespace(id=67890),
                                       message=self.message(67890, ""), answer=AsyncMock())
            await self.callback_handler("on_start_menu")(callback)
            self.assertNotIn("⚙️ Доступ к приложению", self.inline_labels(callback.message))
            callback.message.answer.reset_mock()
            for data in ("preview:open", "preview:old:save"):
                callback.data = data
                await self.callback_handler("on_preview_menu")(callback)
            callback.message.answer.assert_not_awaited()
            self.context.app_menu.sync.assert_not_awaited()
            await self.message_handler("on_start")(self.start_message(24680))
            self.context.app_menu.sync.assert_awaited_once_with(24680, removed=False)
            await self.message_handler("on_service_admin_remove")(
                self.message(67890, "/service_admin_remove sound 24680"))
            self.context.app_menu.sync.assert_awaited_with(24680, removed=True)

        asyncio.run(run())

    def test_system_info_is_visible_to_super_admin_and_refresh_is_read_only(self):
        from bot.ui import plain_text
        async def run():
            self.context.system_info = SimpleNamespace(snapshot=MagicMock(return_value=self.system_info_fixture()))
            callback = SimpleNamespace(data="menu:system_info", from_user=SimpleNamespace(id=67890),
                                       message=self.message(67890, ""), answer=AsyncMock())
            await self.callback_handler("on_start_menu")(callback)
            text = callback.message.answer.await_args.args[0]
            self.assertIn("test-host", text)
            self.assertIn("PR #165", plain_text(text))
            self.assertNotIn("b" * 40, text)
            self.assertEqual(self.inline_labels(callback.message),
                             ["🔄 Обновить сведения", "⬅️ К главному меню", "? Справка"])
            refreshed = await self.press_inline(callback.message, "🔄 Обновить сведения", "on_start_menu")
            self.assertEqual(self.context.system_info.snapshot.call_count, 2)
            help_screen = await self.press_inline(refreshed.message, "? Справка", "on_start_menu")
            self.assertIn("не запускает обновление", help_screen.message.answer.await_args.args[0])
            self.assertEqual(self.context.system_info.snapshot.call_count, 2)
            self.context.bot.send_document.assert_not_awaited()
        asyncio.run(run())

    def test_system_info_report_opens_web_app_for_configured_admin(self):
        async def run():
            self.context.system_info = SimpleNamespace(snapshot=MagicMock(return_value=self.system_info_fixture()))
            self.context.report_url = "https://bot.example.org/reports/"
            callback = SimpleNamespace(data="menu:system_info", from_user=SimpleNamespace(id=67890),
                                       message=self.message(67890, ""), answer=AsyncMock())
            await self.callback_handler("on_start_menu")(callback)
            rows = callback.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual(rows[0][0].text, "📊 Журнал напоминаний")
            self.assertEqual(rows[0][0].web_app.url, self.context.report_url)
            self.assertEqual(rows[1][0].text, "🔄 Обновить сведения")
        asyncio.run(run())

    def test_system_info_denies_service_admin_and_participant_callbacks(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)
            self.context.system_info = SimpleNamespace(snapshot=MagicMock(return_value=self.system_info_fixture()))
            for actor in (24680, 99999):
                for operation in ("system_info", "system_info_help"):
                    callback = SimpleNamespace(data=f"menu:{operation}", from_user=SimpleNamespace(id=actor),
                                               message=self.message(actor, ""), answer=AsyncMock())
                    await self.callback_handler("on_start_menu")(callback)
                    text = callback.answer.await_args.args[0]
                    self.assertIn("суперадминистратору", text)
                    self.assertNotIn("test-host", text)
                    callback.message.answer.assert_not_awaited()
            self.context.system_info.snapshot.assert_not_called()
        asyncio.run(run())

    def test_system_info_never_shows_in_a_group_chat(self):
        async def run():
            self.context.system_info = SimpleNamespace(snapshot=MagicMock(return_value=self.system_info_fixture()))
            callback = SimpleNamespace(data="menu:system_info", from_user=SimpleNamespace(id=67890),
                                       message=self.message(67890, "", chat_type="group"), answer=AsyncMock())
            await self.callback_handler("on_start_menu")(callback)
            callback.message.answer.assert_not_awaited()
            self.context.system_info.snapshot.assert_not_called()
        asyncio.run(run())

    def test_system_info_rechecks_permissions_after_read(self):
        async def run():
            revoked = False
            def snapshot(registry):
                nonlocal revoked
                revoked = True
                return self.system_info_fixture()
            self.context.system_info = SimpleNamespace(snapshot=snapshot)
            callback = SimpleNamespace(data="menu:system_info", from_user=SimpleNamespace(id=67890),
                                       message=self.message(67890, ""), answer=AsyncMock())
            with patch.object(self.registry, "is_super_admin", side_effect=lambda actor: not revoked):
                await self.callback_handler("on_start_menu")(callback)
            text = callback.message.answer.await_args.args[0]
            self.assertIn("Недостаточно прав", text)
            self.assertNotIn("test-host", text)
        asyncio.run(run())

    def test_delayed_system_info_or_help_cannot_replace_start_during_callback_cleanup(self):
        async def run():
            for operation in ("system_info", "system_info_help"):
                for stage in ("answer", "cleanup"):
                    with self.subTest(operation=operation, stage=stage):
                        self.context.system_info = SimpleNamespace(snapshot=MagicMock(return_value=self.system_info_fixture()))
                        callback = SimpleNamespace(data=f"menu:{operation}", from_user=SimpleNamespace(id=67890),
                                                   message=self.message(67890, ""), answer=AsyncMock())
                        navigated = False
                        async def navigate(*args, **kwargs):
                            nonlocal navigated
                            if not navigated:
                                navigated = True
                                await self.message_handler("on_start")(self.message(67890, "/start"))
                        if stage == "answer":
                            callback.answer.side_effect = navigate
                            await self.callback_handler("on_start_menu")(callback)
                        else:
                            with patch("bot.handlers.clean_previous_message", side_effect=navigate), \
                                    patch("bot.handlers.clean_previous_message_by_id", side_effect=navigate):
                                await self.callback_handler("on_start_menu")(callback)
                        self.assertTrue(navigated)
                        self.context.system_info.snapshot.assert_not_called()
                        callback.message.answer.assert_not_awaited()
        asyncio.run(run())

    def test_system_info_rejects_old_source_message_and_keeps_current_callback_valid(self):
        async def run():
            start = self.message(67890, "/start")
            start.answer.return_value = SimpleNamespace(message_id=10001)
            await self.message_handler("on_start")(start)
            self.context.system_info = SimpleNamespace(snapshot=MagicMock(return_value=self.system_info_fixture()))
            async def press(source, operation, result_id):
                message = self.message(67890, "")
                message.message_id = source
                message.answer.return_value = SimpleNamespace(message_id=result_id)
                callback = SimpleNamespace(data=f"menu:{operation}", from_user=SimpleNamespace(id=67890),
                                           message=message, answer=AsyncMock())
                await self.callback_handler("on_start_menu")(callback)
                return callback
            stale = await press(9999, "system_info", 10002)
            self.assertIn("устарел", stale.answer.await_args.args[0])
            stale.message.answer.assert_not_awaited()
            self.context.system_info.snapshot.assert_not_called()
            current = await press(10001, "system_info", 10003)
            self.assertIn("Релиз:", current.message.answer.await_args.args[0])
            old_help = await press(10001, "system_info_help", 10004)
            self.assertIn("устарел", old_help.answer.await_args.args[0])
            old_help.message.answer.assert_not_awaited()
            help_screen = await press(10003, "system_info_help", 10005)
            self.assertIn("Справка", help_screen.message.answer.await_args.args[0])
            refreshed = await press(10005, "system_info", 10006)
            self.assertIn("Релиз:", refreshed.message.answer.await_args.args[0])
            self.assertEqual(self.context.system_info.snapshot.call_count, 2)
        asyncio.run(run())

    def test_unauthorized_diagnostics_preserve_current_pending_workflow(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)
            self.context.system_info = SimpleNamespace(snapshot=MagicMock(return_value=self.system_info_fixture()))
            handler = self.callback_handler("on_start_menu")
            state = inspect.getclosurevars(handler).nonlocals
            for actor in (24680, 99999):
                for operation in ("system_info", "system_info_help"):
                    with self.subTest(actor=actor, operation=operation):
                        pending = {"operation": "readiness_member", "menu_message_id": 55,
                                   "menu_chat_id": actor, "selected": ["Task"]}
                        state["pending_inputs"][actor] = pending
                        state["nav_state"][actor] = {"screen": 55, "shown": False, "helpers": []}
                        message = self.message(actor, "")
                        message.message_id = 55
                        callback = SimpleNamespace(data=f"menu:{operation}", from_user=SimpleNamespace(id=actor),
                                                   message=message, answer=AsyncMock())
                        await handler(callback)
                        self.assertIs(state["pending_inputs"].get(actor), pending)
                        self.assertEqual(state["nav_state"][actor]["screen"], 55)
                        message.answer.assert_not_awaited()
            self.context.system_info.snapshot.assert_not_called()
        asyncio.run(run())

    def test_newest_diagnostics_request_wins_when_older_read_finishes_first(self):
        async def run():
            start = self.message(67890, "/start")
            start.answer.return_value = SimpleNamespace(message_id=11001)
            await self.message_handler("on_start")(start)
            self.context.system_info = SimpleNamespace(snapshot=MagicMock())
            entered = [asyncio.Event(), asyncio.Event()]
            release = [asyncio.Event(), asyncio.Event()]
            count = 0
            async def read(*args):
                nonlocal count
                index = count
                count += 1
                entered[index].set()
                await release[index].wait()
                return {**self.system_info_fixture(), "host": "older-host" if index == 0 else "newer-host"}
            def callback(result_id):
                message = self.message(67890, "")
                message.message_id = 11001
                message.answer.return_value = SimpleNamespace(message_id=result_id)
                return SimpleNamespace(data="menu:system_info", from_user=SimpleNamespace(id=67890),
                                       message=message, answer=AsyncMock())
            first, second = callback(11002), callback(11003)
            with patch("bot.handlers.asyncio.to_thread", side_effect=read):
                old = asyncio.create_task(self.callback_handler("on_start_menu")(first))
                await asyncio.wait_for(entered[0].wait(), timeout=3)
                new = asyncio.create_task(self.callback_handler("on_start_menu")(second))
                try:
                    await asyncio.wait_for(entered[1].wait(), timeout=3)
                    release[0].set()
                    await asyncio.wait_for(old, timeout=3)
                    release[1].set()
                    await asyncio.wait_for(new, timeout=3)
                finally:
                    for event in release:
                        event.set()
                    await asyncio.gather(old, new)
            first.message.answer.assert_not_awaited()
            text = second.message.answer.await_args.args[0]
            self.assertIn("newer-host", text)
            self.assertNotIn("older-host", text)
        asyncio.run(run())

    def test_start_menu_admins_item_offers_add_and_remove(self):
        async def run():
            callback = SimpleNamespace(
                data="menu:service_admins",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_start_menu")(callback)
            self.assertEqual(
                self.callback_data_list(callback.message),
                ["menu:service_admin_add", "menu:service_admin_remove",
                 "menu:start"],
            )
            self.registry.add_service_admin(67890, "sound", 24680)
            denied = SimpleNamespace(
                data="menu:service_admins",
                from_user=SimpleNamespace(id=24680),
                message=self.message(24680, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_start_menu")(denied)
            self.assertIn(
                "супер-администратор", denied.message.answer.await_args.args[0]
            )
            self.assertEqual(
                self.callback_data_list(denied.message), ["menu:start", "menu:start"]
            )

        asyncio.run(run())

    def test_start_menu_rejects_unknown_operation(self):
        async def run():
            callback = SimpleNamespace(
                data="menu:drop_everything",
                from_user=SimpleNamespace(id=24680),
                message=self.message(24680, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_start_menu")(callback)

            callback.message.answer.assert_not_awaited()
            self.assertIn("устарело", callback.answer.await_args.args[0])

        asyncio.run(run())

    def test_start_refreshes_command_menu_for_role(self):
        async def run():
            self.context.bot.set_my_commands = AsyncMock()
            self.context.bot.delete_my_commands = AsyncMock()
            self.registry.add_service_admin(67890, "sound", 24680)

            await self.message_handler("on_start")(self.start_message(24680))
            commands = [
                item.command
                for item in self.context.bot.set_my_commands.await_args.args[0]
            ]
            self.assertIn("service_notify", commands)
            self.assertIn("service_contact", commands)
            self.assertNotIn("service_admin_add", commands)
            self.assertEqual(
                self.context.bot.set_my_commands.await_args.kwargs[
                    "scope"
                ].chat_id,
                24680,
            )

            await self.message_handler("on_start")(self.start_message(5555))
            self.assertEqual(
                self.context.bot.delete_my_commands.await_args.kwargs[
                    "scope"
                ].chat_id,
                5555,
            )

        asyncio.run(run())

    async def open_service_setup(self, service_id="sound", actor_id=67890):
        callback = SimpleNamespace(
            data=f"service:service_setup:{service_id}",
            from_user=SimpleNamespace(id=actor_id),
            message=self.message(actor_id, ""),
            answer=AsyncMock(),
        )
        await self.callback_handler("on_service_selected")(callback)
        return callback.message.answer.await_args.args[0]

    def test_settings_show_linked_group_chat_title_and_admin(self):
        async def run():
            self.registry.set_group_chat(67890, "sound", -100777, enabled=True)
            self.registry.add_service_admin(67890, "sound", 24680, display_name="Ольга")
            self.context.bot.get_chat = AsyncMock(
                return_value=SimpleNamespace(title="Звук <команда>", username="sound_chat")
            )
            message = self.message(67890, "/service_settings sound")
            await self.message_handler("on_service_settings")(message)
            self.context.bot.get_chat.assert_not_awaited()

            text = await self.open_service_setup()
            self.assertIn("⚙️ ЗВУК › Настройки · 🟢 включено", text)
            self.assertIn('📡 Telegram · «<a href="https://t.me/sound_chat">Звук &lt;команда&gt;</a>»', text)
            self.assertIn("<code>/here sound</code>", text)
            self.assertIn('👤 Администраторы · 1\n<a href="tg://user?id=24680">Ольга</a>', text)
            self.assertNotIn("-100777", text)
            self.context.bot.get_chat.assert_awaited_once_with(-100777)

        asyncio.run(run())

    def test_service_setup_shows_next_send_only_when_deliverable(self):
        async def run():
            self.registry.set_group_chat(67890, "sound", -100777, enabled=True)
            text = await self.open_service_setup()
            self.assertIn("✉️ Ближайшая отправка", text)

            self.registry.set_service_enabled(67890, "sound", False)
            text = await self.open_service_setup()
            self.assertNotIn("Ближайшая отправка", text)
            self.assertIn("служение выключено", text)

        asyncio.run(run())

    def test_single_service_rechecks_access_after_navigation_hint(self):
        async def run():
            actor = 24680
            self.registry.add_service_admin(67890, "sound", actor)
            message = self.message(actor, "/services")

            async def answer(text, **kwargs):
                if text == NAV_HINT:
                    self.registry.remove_service_admin(67890, "sound", actor)
                return SimpleNamespace(message_id=701)

            message.answer.side_effect = answer
            await self.message_handler("on_services")(message)
            self.assertEqual([x.args[0] for x in message.answer.await_args_list], [NAV_HINT])

        asyncio.run(run())

    def test_service_setup_rechecks_access_after_navigation_hint(self):
        async def run():
            actor = 24680
            self.registry.set_group_chat(67890, "sound", -100777, enabled=True)
            self.registry.add_service_admin(67890, "sound", actor)
            self.context.bot.get_chat = AsyncMock(return_value=SimpleNamespace(
                title="Закрытая группа", invite_link="https://t.me/+example",
            ))
            message = self.message(actor, "")

            async def answer(text, **kwargs):
                if text == NAV_HINT:
                    self.registry.remove_service_admin(67890, "sound", actor)
                return SimpleNamespace(message_id=701)

            message.answer.side_effect = answer
            callback = SimpleNamespace(
                data="service:service_setup:sound", from_user=message.from_user,
                message=message, answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(callback)
            self.assertEqual([x.args[0] for x in message.answer.await_args_list], [NAV_HINT])

        asyncio.run(run())

    def test_service_setup_rechecks_access_after_reading_chat_title(self):
        async def run():
            self.registry.set_group_chat(67890, "sound", -100777, enabled=True)
            self.registry.add_service_admin(67890, "sound", 24680)

            async def revoke_access(chat_id):
                self.registry.remove_service_admin(67890, "sound", 24680)
                return SimpleNamespace(title="Закрытая группа", invite_link="https://t.me/+example")

            self.context.bot.get_chat = AsyncMock(side_effect=revoke_access)
            text = await self.open_service_setup(actor_id=24680)
            self.assertIn("Недостаточно прав", text)
            self.assertNotIn("Закрытая группа", text)
            self.assertNotIn("https://t.me/", text)
            self.assertNotIn("Администраторы", text)

        asyncio.run(run())

    def test_service_setup_warns_when_group_chat_missing(self):
        async def run():
            self.registry.set_service_enabled(67890, "sound", True)
            text = await self.open_service_setup()
            self.assertNotIn("Ближайшая отправка", text)
            self.assertIn("не задан групповой чат", text)

            code = self.registry.issue_max_link_code(67890, "sound")
            self.registry.redeem_max_link_code(code, -100778, "Команда MAX")
            text = await self.open_service_setup()
            self.assertIn("MAX · «Команда MAX»", text)
            self.assertIn("✉️ Ближайшая отправка", text)
            self.assertNotIn("не задан групповой чат", text)

        asyncio.run(run())

    def test_service_setup_falls_back_to_chat_id(self):
        async def run():
            self.registry.set_group_chat(67890, "sound", -100777, enabled=True)
            self.context.bot.get_chat = AsyncMock(
                side_effect=TelegramAPIError(method=MagicMock(), message="no")
            )
            text = await self.open_service_setup()

            self.assertIn(
                "📡 Telegram · <code>-100777</code>",
                text,
            )

        asyncio.run(run())

    def personal_flow(self, actor_id):
        """Return helpers that drive /my_notifications screens for one user."""
        message_id = [700]

        def message(text=""):
            message_id[0] += 1
            return SimpleNamespace(
                from_user=SimpleNamespace(id=actor_id, first_name="Анна"),
                chat=SimpleNamespace(type="private", id=actor_id),
                text=text,
                answer=AsyncMock(
                    return_value=SimpleNamespace(message_id=message_id[0])
                ),
            )

        handler = self.callback_handler("on_personal_notifications_callback")

        async def press(source, predicate):
            button = next(
                button
                for row in source.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if predicate(button)
            )
            result = SimpleNamespace(
                data=button.callback_data,
                from_user=SimpleNamespace(id=actor_id),
                message=message(),
                answer=AsyncMock(),
            )
            await handler(result)
            press.last_callback = result
            return result.message

        return message, press

    def rules(self, actor_id, task="Микшер"):
        entry = self.registry.get_user_text(actor_id, "sound", task)
        if entry is None:
            return []
        return [
            (item["reminder_days"], item["reminder_time"], bool(item["enabled"]))
            for item in self.registry.list_schedules(entry["id"])
        ]

    def test_personal_service_screen_admin_rule_is_toggle_only(self):
        async def run():
            actor_id = 4601
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Имя из расписания", actor_id
            )
            message, press = self.personal_flow(actor_id)
            command = message("/my_notifications")
            await self.message_handler("on_my_notifications")(command)
            screen = await press(command, lambda b: "ЗВУК" in b.text)
            self.assertIn("Напоминаний: 0 (своих — до 10)", screen.answer.await_args.args[0])
            screen = await press(screen, lambda b: b.text == "🔔 Включить")
            self.assertEqual(self.rules(actor_id), [(1, "18:00", True)])
            rule = await press(screen, lambda b: "👤 Микшер" in b.text)
            labels = [
                button.text
                for row in rule.answer.await_args.kwargs["reply_markup"].inline_keyboard
                for button in row
            ]
            self.assertIn("🔕 Выключить", labels)
            self.assertIn("📋 Копировать как своё", labels)
            self.assertNotIn("⏰ Изменить время", labels)
            self.assertNotIn("🗑 Удалить", labels)
            self.assertIn("настроил админ", rule.answer.await_args.args[0])
            self.assertIn(
                "Заголовок: 🔔 Звук · Микшер · дата служения",
                rule.answer.await_args.args[0],
            )
            await press(rule, lambda b: b.text == "🔕 Выключить")
            self.assertEqual(self.rules(actor_id), [(1, "18:00", False)])

        asyncio.run(run())

    def test_personal_rule_card_matches_single_task_label_setting(self):
        async def run():
            actor_id = 4611
            task = self.registry.list_service_tasks("office_cleaning")[0]
            self.registry.set_responsible_contact(
                67890, "office_cleaning", task["name"], "Имя из расписания", actor_id
            )
            self.context.load_service_task_assignments.return_value = {
                task["name"]: ["Имя из расписания"]
            }
            message, press = self.personal_flow(actor_id)
            for show in (False, True):
                with self.subTest(show_schedule_label=show):
                    self.registry.set_service_task_schedule_label(
                        67890, "office_cleaning", task["name"], show
                    )
                    command = message("/my_notifications")
                    await self.message_handler("on_my_notifications")(command)
                    screen = await press(command, lambda b: "УБОРКА В ОФИСЕ" in b.text)
                    if not show:
                        screen = await press(screen, lambda b: b.text == "🔔 Включить")
                    rule = await press(screen, lambda b: "👤" in b.text)
                    text = rule.answer.await_args.args[0]
                    title = "Заголовок: 🔔 Уборка в офисе · "
                    if show:
                        title += task["name"] + " · "
                    self.assertIn(title + "дата служения\n", text)
                    # The task stays visible as the rule's editable subject.
                    self.assertIn("напоминание · " + task["name"], text)

        asyncio.run(run())

    def test_personal_own_rule_add_edit_copy_delete(self):
        async def run():
            actor_id = 4602
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Имя из расписания", actor_id
            )
            message, press = self.personal_flow(actor_id)
            command = message("/my_notifications")
            await self.message_handler("on_my_notifications")(command)
            screen = await press(command, lambda b: "ЗВУК" in b.text)
            screen = await press(screen, lambda b: b.text == "➕ Своё напоминание")
            self.assertIn("Когда напомнить", screen.answer.await_args.args[0])
            await press(screen, lambda b: b.text == "✏️ Ввести вручную")
            text_handler = self.message_handler("on_service_parameter")
            invalid = message("9 07:30")
            await text_handler(invalid)
            self.assertIn("от 0 до 6", invalid.answer.await_args.args[0])
            rule = message("0 07:30")
            await text_handler(rule)
            self.assertEqual(self.rules(actor_id), [(0, "07:30", True)])
            self.assertIn("✏️ Своё напоминание", rule.answer.await_args.args[0])
            # Своё напоминание не включает всё служение: иначе заработали бы
            # и остальные напоминания.
            self.assertFalse(
                self.registry.get_user_notifications_enabled(actor_id, "sound")
            )
            self.assertIn(
                "уведомления служения выключены", rule.answer.await_args.args[0]
            )

            await press(rule, lambda b: b.text == "✏️ Изменить текст")
            wrong = message("Текст {unknown}")
            await text_handler(wrong)
            self.assertIn("⚠️", wrong.answer.await_args.args[0])
            saved = message("Не забудь пульт, {name}")
            await text_handler(saved)
            self.assertIn("Не забудь пульт", saved.answer.await_args.args[0])

            copy = await press(saved, lambda b: b.text == "📋 Копировать как своё")
            self.assertIn("выключено", copy.answer.await_args.args[0])
            self.assertEqual(
                sorted(self.rules(actor_id)),
                [(0, "07:30", False), (0, "07:30", True)],
            )
            confirm = await press(copy, lambda b: b.text == "🗑 Удалить")
            service = await press(confirm, lambda b: b.text == "🗑 Да, удалить")
            self.assertEqual(self.rules(actor_id), [(0, "07:30", True)])
            self.assertIn("Напоминаний: 1 (своих — до 10)", service.answer.await_args.args[0])

        asyncio.run(run())

    def test_copy_of_legacy_long_text_is_shortened(self):
        async def run():
            import sqlite3 as _sqlite3

            actor_id = 4604
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Имя из расписания", actor_id
            )
            text_id = self.registry.ensure_user_text(actor_id, "sound", "Микшер")
            rule = self.registry.add_schedule(text_id, 2, "10:00", origin="user")
            with _sqlite3.connect(self.registry.path) as connection:
                connection.execute(
                    "UPDATE user_reminder_schedules SET body = ? WHERE id = ?",
                    ("длинно {name} " * 400 + "{name}", rule["id"]),
                )
            message, press = self.personal_flow(actor_id)
            command = message("/my_notifications")
            await self.message_handler("on_my_notifications")(command)
            screen = await press(command, lambda b: "ЗВУК" in b.text)
            card = await press(screen, lambda b: "✏️ Микшер" in b.text)
            await press(card, lambda b: b.text == "📋 Копировать как своё")
            bodies = [
                item["body"] for item in
                self.registry.list_user_service_schedules(actor_id, "sound")
            ]
            self.assertEqual(len(bodies), 2)
            self.assertLessEqual(min(len(body) for body in bodies), 3000)
            # Длинное слово без пробелов не теряется целиком.
            with _sqlite3.connect(self.registry.path) as connection:
                connection.execute(
                    "UPDATE user_reminder_schedules SET body = ? WHERE id = ?",
                    ("я" * 2999 + "{name} b\nконец", rule["id"]),
                )
            command = message("/my_notifications")
            await self.message_handler("on_my_notifications")(command)
            screen = await press(command, lambda b: "ЗВУК" in b.text)
            original = await press(
                screen, lambda b: "✏️ Микшер" in b.text and "10:00" in b.text
            )
            await press(original, lambda b: b.text == "📋 Копировать как своё")
            copies = [
                item["body"] for item in
                self.registry.list_user_service_schedules(actor_id, "sound")
                if item["id"] != rule["id"]
            ]
            self.assertIn("я" * 2999, copies)

        asyncio.run(run())

    def test_personal_rules_limited_to_ten_per_service(self):
        async def run():
            actor_id = 4603
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Имя из расписания", actor_id
            )
            text_id = self.registry.ensure_user_text(actor_id, "sound", "Микшер")
            for index in range(10):
                self.registry.add_schedule(
                    text_id, index % 7, f"1{index}:00", origin="user"
                )
            with self.assertRaises(ValueError):
                self.registry.add_schedule(text_id, 0, "09:00", origin="user")
            message, press = self.personal_flow(actor_id)
            command = message("/my_notifications")
            await self.message_handler("on_my_notifications")(command)
            screen = await press(command, lambda b: "ЗВУК" in b.text)
            labels = [
                button.text
                for row in screen.answer.await_args.kwargs["reply_markup"].inline_keyboard
                for button in row
            ]
            self.assertNotIn("➕ Своё напоминание", labels)

        asyncio.run(run())

    def personal_toggle(self, actor_id):
        async def run():
            message, press = self.personal_flow(actor_id)
            command = message("/my_notifications")
            await self.message_handler("on_my_notifications")(command)
            screen = await press(command, lambda b: "ЗВУК" in b.text)
            await press(screen, lambda b: b.text == "🔔 Включить")
            args = press.last_callback.answer.await_args.args
            return args[0] if args else None

        return run()

    def test_enable_keeps_existing_enabled_rule_instead_of_default(self):
        async def run():
            actor_id = 4603
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Имя из расписания", actor_id
            )
            text_id = self.registry.upsert_user_text(
                actor_id, "sound", "Микшер", None
            )
            self.registry.add_schedule(text_id, 3, "09:00")
            await self.personal_toggle(actor_id)

            self.assertEqual(self.rules(actor_id), [(3, "09:00", True)])
            self.assertTrue(
                self.registry.get_user_notifications_enabled(actor_id, "sound")
            )

        asyncio.run(run())

    def test_enable_is_refused_when_all_current_rules_are_disabled(self):
        async def run():
            actor_id = 4609
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Имя из расписания", actor_id
            )
            text_id = self.registry.upsert_user_text(
                actor_id, "sound", "Микшер", None
            )
            rule = self.registry.add_schedule(text_id, 3, "09:00")
            self.registry.update_schedule(rule["id"], enabled=False)
            toast = await self.personal_toggle(actor_id)

            self.assertEqual(self.rules(actor_id), [(3, "09:00", False)])
            self.assertFalse(
                self.registry.get_user_notifications_enabled(actor_id, "sound")
            )
            self.assertIn("выключены", toast)

        asyncio.run(run())

    def test_enable_ignores_rules_of_tasks_missing_from_schedule(self):
        async def run():
            actor_id = 4610
            for task in ("Микшер", "Пульт"):
                self.registry.set_responsible_contact(
                    67890, "sound", task, "Имя из расписания", actor_id
                )
            stale = self.registry.upsert_user_text(
                actor_id, "sound", "Пульт", None
            )
            self.registry.add_schedule(stale, 2, "10:00")
            await self.personal_toggle(actor_id)

            self.assertEqual(self.rules(actor_id), [(1, "18:00", True)])
            self.assertEqual(
                self.rules(actor_id, "Пульт"), [(2, "10:00", True)]
            )
            self.assertTrue(
                self.registry.get_user_notifications_enabled(actor_id, "sound")
            )

        asyncio.run(run())

    def test_enable_is_refused_when_only_stale_rules_exist(self):
        async def run():
            actor_id = 4611
            self.registry.set_responsible_contact(
                67890, "sound", "Пульт", "Имя из расписания", actor_id
            )
            stale = self.registry.upsert_user_text(
                actor_id, "sound", "Пульт", None
            )
            self.registry.add_schedule(stale, 2, "10:00")
            toast = await self.personal_toggle(actor_id)

            self.assertFalse(
                self.registry.get_user_notifications_enabled(actor_id, "sound")
            )
            self.assertIn("нет ваших задач", toast)

        asyncio.run(run())

    def _two_current_tasks(self, actor_id):
        for task in ("Микшер", "Пульт"):
            self.registry.set_responsible_contact(
                67890, "sound", task, "Имя из расписания", actor_id
            )
        self.context.load_service_task_assignments = AsyncMock(
            return_value={
                "Микшер": ["Имя из расписания"],
                "Пульт": ["Имя из расписания"],
            }
        )
        return self.registry.upsert_user_text(
            actor_id, "sound", "Микшер", None
        )

    def test_enable_adds_default_rule_for_uncovered_task(self):
        async def run():
            actor_id = 4612
            text_id = self._two_current_tasks(actor_id)
            self.registry.add_schedule(text_id, 3, "09:00")
            await self.personal_toggle(actor_id)

            self.assertEqual(self.rules(actor_id), [(3, "09:00", True)])
            self.assertEqual(
                self.rules(actor_id, "Пульт"), [(1, "18:00", True)]
            )
            self.assertTrue(
                self.registry.get_user_notifications_enabled(actor_id, "sound")
            )

        asyncio.run(run())

    def test_enable_sees_bindings_created_by_schedule_loader(self):
        async def run():
            actor_id = 4612
            self.registry.bind_service_member(
                67890, "sound", "Имя из расписания", actor_id, tasks=("Микшер",),
            )
            assignments = {
                "Микшер": ["Имя из расписания"],
                "Пульт": ["Имя из расписания"],
            }

            async def load(service_id):
                self.registry.ensure_member_contacts(service_id, assignments)
                return assignments

            self.context.load_service_task_assignments = load
            await self.personal_toggle(actor_id)
            self.assertEqual(self.rules(actor_id, "Пульт"), [(1, "18:00", True)])

        asyncio.run(run())

    def test_enable_with_disabled_rule_still_covers_other_task(self):
        async def run():
            actor_id = 4613
            text_id = self._two_current_tasks(actor_id)
            rule = self.registry.add_schedule(text_id, 3, "09:00")
            self.registry.update_schedule(rule["id"], enabled=False)
            await self.personal_toggle(actor_id)

            self.assertEqual(self.rules(actor_id), [(3, "09:00", False)])
            self.assertEqual(
                self.rules(actor_id, "Пульт"), [(1, "18:00", True)]
            )
            self.assertTrue(
                self.registry.get_user_notifications_enabled(actor_id, "sound")
            )

        asyncio.run(run())

    def test_enable_with_stored_rule_is_refused_when_schedule_unavailable(self):
        async def run():
            actor_id = 4614
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Имя из расписания", actor_id
            )
            text_id = self.registry.upsert_user_text(
                actor_id, "sound", "Микшер", None
            )
            self.registry.add_schedule(text_id, 3, "09:00")
            message, press = self.personal_flow(actor_id)
            command = message("/my_notifications")
            await self.message_handler("on_my_notifications")(command)
            screen = await press(command, lambda b: "ЗВУК" in b.text)
            self.context.load_service_task_assignments = AsyncMock(
                side_effect=RuntimeError("offline")
            )
            with patch("bot.handlers.PERSONAL_TASK_CACHE_TTL_SECONDS", -1):
                await press(screen, lambda b: b.text == "🔔 Включить")

            self.assertFalse(
                self.registry.get_user_notifications_enabled(actor_id, "sound")
            )
            self.assertIn(
                "не загрузился",
                press.last_callback.answer.await_args.args[0],
            )

        asyncio.run(run())

    def test_bulk_enable_adds_default_rule_per_service(self):
        async def run():
            actor_id = 4604
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Имя из расписания", actor_id
            )
            message, press = self.personal_flow(actor_id)
            command = message("/my_notifications")
            await self.message_handler("on_my_notifications")(command)
            await press(command, lambda b: b.text == "✅ Включить все")

            self.assertEqual(self.rules(actor_id), [(1, "18:00", True)])

        asyncio.run(run())

    def test_default_rule_skipped_when_schedule_unavailable(self):
        async def run():
            actor_id = 4605
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Имя из расписания", actor_id
            )
            message, press = self.personal_flow(actor_id)
            command = message("/my_notifications")
            await self.message_handler("on_my_notifications")(command)
            self.context.load_service_task_assignments = AsyncMock(
                side_effect=OSError("offline")
            )
            await press(command, lambda b: b.text == "✅ Включить все")

            self.assertFalse(
                self.registry.get_user_notifications_enabled(actor_id, "sound")
            )
            self.assertEqual(self.rules(actor_id), [])

        asyncio.run(run())

    def test_bulk_enable_reports_services_that_could_not_get_a_rule(self):
        async def run():
            actor_id = 4606
            for service_id, task in (("sound", "Микшер"), ("books", "Слайды")):
                self.registry.set_responsible_contact(
                    67890, service_id, task, "Имя из расписания", actor_id
                )
            slides_text = self.registry.upsert_user_text(
                actor_id, "books", "Слайды", None
            )
            self.registry.add_schedule(slides_text, 2, "10:00")
            self.context.load_service_task_assignments = AsyncMock(
                side_effect=OSError("offline")
            )
            message, press = self.personal_flow(actor_id)
            command = message("/my_notifications")
            await self.message_handler("on_my_notifications")(command)
            button = next(
                button
                for row in command.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.text == "✅ Включить все"
            )
            callback = SimpleNamespace(
                data=button.callback_data,
                from_user=SimpleNamespace(id=actor_id),
                message=message(),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_personal_notifications_callback")(
                callback
            )

            # Без графика сохранённое правило не проверить: оба служения
            # остаются выключенными, а не только то, где правил нет.
            self.assertFalse(
                self.registry.get_user_notifications_enabled(actor_id, "sound")
            )
            self.assertFalse(
                self.registry.get_user_notifications_enabled(actor_id, "books")
            )
            toast = callback.answer.await_args.args[0]
            self.assertIn("ЗВУК", toast)
            self.assertIn("график не загрузился", toast)

        asyncio.run(run())

    def test_enable_is_refused_when_rule_cannot_be_created(self):
        async def run():
            actor_id = 4607
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Имя из расписания", actor_id
            )
            message, press = self.personal_flow(actor_id)
            command = message("/my_notifications")
            await self.message_handler("on_my_notifications")(command)
            screen = await press(command, lambda b: "ЗВУК" in b.text)
            self.context.load_service_task_assignments = AsyncMock(
                side_effect=RuntimeError("offline")
            )
            with patch("bot.handlers.PERSONAL_TASK_CACHE_TTL_SECONDS", -1):
                button = next(
                    button
                    for row in screen.answer.await_args.kwargs[
                        "reply_markup"
                    ].inline_keyboard
                    for button in row
                    if button.text == "🔔 Включить"
                )
                callback = SimpleNamespace(
                    data=button.callback_data,
                    from_user=SimpleNamespace(id=actor_id),
                    message=message(),
                    answer=AsyncMock(),
                )
                await self.callback_handler(
                    "on_personal_notifications_callback"
                )(callback)

            self.assertFalse(
                self.registry.get_user_notifications_enabled(actor_id, "sound")
            )
            self.assertIn("не загрузился", callback.answer.await_args.args[0])

        asyncio.run(run())

    def test_enable_is_refused_when_user_has_no_current_tasks(self):
        async def run():
            actor_id = 4608
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Имя из расписания", actor_id
            )
            self.context.load_service_task_assignments = AsyncMock(
                return_value={"Пульт": ["Иван"]}
            )
            message, press = self.personal_flow(actor_id)
            command = message("/my_notifications")
            await self.message_handler("on_my_notifications")(command)
            button = next(
                button
                for row in command.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.text == "✅ Включить все"
            )
            callback = SimpleNamespace(
                data=button.callback_data,
                from_user=SimpleNamespace(id=actor_id),
                message=message(),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_personal_notifications_callback")(
                callback
            )

            self.assertFalse(
                self.registry.get_user_notifications_enabled(actor_id, "sound")
            )
            self.assertEqual(self.rules(actor_id), [])
            self.assertIn(
                "нет ваших задач в графике", callback.answer.await_args.args[0]
            )

        asyncio.run(run())

    def test_my_schedule_lists_only_users_upcoming_tasks(self):
        async def run():
            actor_id = 4701
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Алексей", actor_id
            )
            self.context.load_upcoming_service_events = AsyncMock(
                return_value=[
                    ServiceEvent(
                        "sound",
                        date(2026, 10, 25),
                        (
                            ServiceAssignment("Микшер", "Алексей"),
                            ServiceAssignment("Праздник", "Алексей", True),
                            ServiceAssignment("Пульт", "Мария"),
                        ),
                    ),
                    ServiceEvent(
                        "sound",
                        date(2026, 11, 1),
                        (ServiceAssignment("Микшер", "Мария"),),
                    ),
                    ServiceEvent(
                        "sound",
                        date(2026, 11, 8),
                        (ServiceAssignment("Микшер", "Алексей"),),
                    ),
                ]
            )
            message = self.message(actor_id, "/my_schedule")
            await self.message_handler("on_my_schedule")(message)

            self.context.load_upcoming_service_events.assert_awaited_once_with(
                approved_only=True
            )
            text = message.answer.await_args.args[0]
            self.assertIn("🗓 25.10.2026, вс", text)
            self.assertIn("🎚️ ЗВУК · Микшер", text)
            self.assertIn("🗓 08.11.2026, вс", text)
            self.assertNotIn("01.11.2026", text)
            self.assertNotIn("Праздник", text)
            self.assertNotIn("Пульт", text)
            self.assertEqual(
                self.callback_data_list(message),
                ["menu:my_month", "menu:my_notifications", "menu:start"],
            )

        asyncio.run(run())

    def test_my_schedule_reports_empty_and_failed_loads(self):
        async def run():
            actor_id = 4702
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Алексей", actor_id
            )
            self.context.load_upcoming_service_events = AsyncMock(return_value=[])
            message = self.message(actor_id, "/my_schedule")
            await self.message_handler("on_my_schedule")(message)
            self.assertIn("назначений в графике нет", message.answer.await_args.args[0])

            self.context.load_upcoming_service_events = AsyncMock(
                side_effect=RuntimeError("bad workbook")
            )
            message = self.message(actor_id, "/my_schedule")
            await self.message_handler("on_my_schedule")(message)
            self.assertIn(
                "Не удалось загрузить график", message.answer.await_args.args[0]
            )

            message = self.message(5555, "/my_schedule")
            await self.message_handler("on_my_schedule")(message)
            self.assertIn("не привязаны", message.answer.await_args.args[0])

        asyncio.run(run())

    def test_start_menu_opens_my_schedule_and_home(self):
        async def run():
            actor_id = 4703
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Алексей", actor_id
            )
            self.context.load_upcoming_service_events = AsyncMock(return_value=[])
            for data, expected in (
                ("menu:my_schedule", "📅 Мои служения"),
                ("menu:start", "Здравствуйте, Анна"),
            ):
                callback = SimpleNamespace(
                    data=data,
                    from_user=SimpleNamespace(id=actor_id, first_name="Анна"),
                    message=self.message(actor_id, ""),
                    answer=AsyncMock(),
                )
                await self.callback_handler("on_start_menu")(callback)
                self.assertIn(expected, callback.message.answer.await_args.args[0])

        asyncio.run(run())

    def test_service_card_is_hub_for_super_admin(self):
        async def run():
            message = self.message(67890, "/service_settings sound")
            await self.message_handler("on_service_settings")(message)

            self.assertEqual(
                self.callback_data_list(message),
                [
                    "service:service_contact:sound",
                    "rdy:month:sound",
                    "svc_tasks:open:sound",
                    "service:service_reminders:sound",
                    "service:service_setup:sound",
                    "service:service_help:sound",
                    "service:back_to_services:list",
                ],
            )
            self.assertEqual(message.answer.await_args.args[0], "<b>📋 ЗВУК · 🔴 выключено</b>")

            def callback(data, actor_id=67890):
                return SimpleNamespace(
                    data=data, from_user=SimpleNamespace(id=actor_id),
                    message=self.message(actor_id, ""), answer=AsyncMock(),
                )

            # «⚙️ Настройки»: групповой чат и админы (у суперадмина).
            setup = callback("service:service_setup:sound")
            await self.callback_handler("on_service_selected")(setup)
            self.assertIn("👤 Администраторы · ⚪ не назначены", setup.message.answer.await_args.args[0])
            self.assertEqual(
                self.callback_data_list(setup.message),
                ["service:service_chat:sound", "service:service_admin_add:sound",
                 "service:service_admin_remove:sound",
                 "admin_name:list:sound",
                 "service:service_chat_disable:sound",
                 "service:service_settings:sound"],
            )
            self.registry.add_service_admin(67890, "sound", 3003, "some_admin")
            self.registry.add_service_admin(67890, "sound", 3004)
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Имя участника", 3003,
            )
            setup = callback("service:service_setup:sound")
            await self.callback_handler("on_service_selected")(setup)
            self.assertIn("@some_admin", setup.message.answer.await_args.args[0])
            self.assertIn("Имя неизвестно", setup.message.answer.await_args.args[0])
            self.assertNotIn("Имя участника", setup.message.answer.await_args.args[0])
            names = callback("admin_name:list:sound")
            await self.callback_handler("on_admin_name")(names)
            edit_data = next(
                data for data in self.callback_data_list(names.message)
                if data.startswith("admin_name:edit:sound:")
            )
            edit = callback(edit_data)
            await self.callback_handler("on_admin_name")(edit)
            await self.message_handler("on_service_parameter")(
                self.message(67890, "Анна")
            )
            self.assertEqual(self.registry.service_admin_display_names("sound")[3003], "Анна")
            setup = callback("service:service_setup:sound")
            await self.callback_handler("on_service_selected")(setup)
            self.assertIn("Анна", setup.message.answer.await_args.args[0])
            self.assertNotIn("@some_admin", setup.message.answer.await_args.args[0])
            forbidden = callback("admin_name:list:sound", 3003)
            await self.callback_handler("on_admin_name")(forbidden)
            forbidden.answer.assert_awaited_once_with("Недостаточно прав.")
            forbidden.message.answer.assert_not_awaited()
            # Проверка доставки — в «📡 Групповой чат» → «Telegram», когда чат назначен.
            chat = callback("service:service_tg:sound")
            await self.callback_handler("on_service_selected")(chat)
            self.assertNotIn(
                "service:test_notify:sound", self.callback_data_list(chat.message)
            )
            self.registry.set_group_chat(67890, "sound", -200, enabled=True)
            chat = callback("service:service_tg:sound")
            await self.callback_handler("on_service_selected")(chat)
            buttons = self.callback_data_list(chat.message)
            self.assertEqual(
                buttons[buttons.index("service:service_chat_set:sound") + 1],
                "service:test_notify:sound",
            )
            helped = callback("service:service_help:sound")
            await self.callback_handler("on_service_selected")(helped)
            self.assertIn(
                "⚙️ Настройки — групповые чаты",
                helped.message.answer.await_args.args[0],
            )
            text = helped.message.answer.await_args.args[0]
            paragraphs = text.split("\n\n")
            self.assertEqual(len(paragraphs), 9)
            for paragraph, prefix in zip(paragraphs, (
                "<b>? Справка · Карточка служения</b>",
                "👥 Команда — участники служения",
                "«🗓 По датам графика»", "📅 График",
                "За кнопкой «🗳 Опрос»", "📋 Задачи", "🔔 Напомнить",
                "⚙️ Настройки", "⬅️ К списку служений",
            )):
                self.assertTrue(paragraph.startswith(prefix), paragraph)
            self.assertIn("сколько ответственных требуется", text)
            self.assertIn("тексты для сообщений в чат.", text)

        asyncio.run(run())

    def test_super_admin_toggles_and_adds_service_tasks(self):
        async def run():
            card = self.message(67890, "/service_settings sound")
            await self.message_handler("on_service_settings")(card)
            opened = SimpleNamespace(
                data="svc_tasks:open:sound",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            opened.message.delete = AsyncMock()
            await self.callback_handler("on_service_tasks")(opened)
            # Карточка служения не остаётся под экраном задач.
            opened.message.delete.assert_awaited_once()
            screen = opened.message.answer.await_args.args[0]
            self.assertIn("ЗВУК · задачи", screen)
            self.assertIn("🔴 🎶 спевка · ⚖️ 1 · выключена", screen)

            task_card = await self._click(
                opened.message,
                lambda button: button.text == "🔴 спевка",
                actor_id=67890,
            )
            toggle = await self._click(
                task_card.message,
                lambda button: button.text == "▶️ Включить",
                actor_id=67890,
            )
            self.assertTrue(
                next(
                    task for task in self.registry.list_service_tasks("sound")
                    if task["name"] == "спевка"
                )["enabled"]
            )
            await self._click(
                toggle.message,
                lambda button: button.text == "➕ Новая задача",
                actor_id=67890,
            )
            added = await self._type("Перевозка", actor_id=67890)
            self.assertIn(
                "✅ Задача «Перевозка» добавлена",
                added.answer.await_args.args[0],
            )
            self.assertIn(
                "Перевозка",
                [task["name"] for task in self.registry.list_service_tasks("sound")],
            )

        asyncio.run(run())

    def test_task_list_merges_unbound_member_and_exact_task_contact(self):
        async def run():
            members = [{"name": "Участник", "tasks": ["спевка"], "telegram_id": None}]
            contacts = [{"name": "Участник", "task": "спевка", "telegram_id": 24680}]
            opened = SimpleNamespace(
                data="svc_tasks:open:sound",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            with (
                patch.object(self.registry, "list_service_members", return_value=members),
                patch.object(self.registry, "list_responsible_contacts", return_value=contacts),
                patch.object(self.registry, "service_display_names", return_value={}),
            ):
                await self.callback_handler("on_service_tasks")(opened)
            screen = opened.message.answer.await_args.args[0]
            self.assertEqual(screen.count("Участник "), 1)
            self.assertIn('href="tg://user?id=24680"', screen)

        asyncio.run(run())

    def test_admin_sets_own_day_for_task(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)
            opened = SimpleNamespace(
                data="svc_tasks:open:sound",
                from_user=SimpleNamespace(id=24680),
                message=self.message(24680, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_tasks")(opened)
            card = await self._click(
                opened.message,
                lambda button: button.text == "🟢 звук",
                actor_id=24680,
            )
            pick = await self._click(
                card.message,
                lambda button: button.text == "📅 День",
                actor_id=24680,
            )
            chosen = await self._click(
                pick.message,
                lambda button: button.text == "📅 ср (вс -4)",
                actor_id=24680,
            )
            screen = chosen.message.answer.await_args.args[0]
            self.assertIn("📋 звук", screen)
            self.assertEqual(
                next(
                    task for task in self.registry.list_service_tasks("sound")
                    if task["name"] == "звук"
                )["day_offset"],
                -4,
            )
            back = await self._click(
                chosen.message,
                lambda button: button.text == "📅 День",
                actor_id=24680,
            )
            reset = await self._click(
                back.message,
                lambda button: button.text == "↩️ Дни служения",
                actor_id=24680,
            )
            self.assertIn("📋 звук", reset.message.answer.await_args.args[0])
            tasks = await self._click(
                reset.message,
                lambda button: button.text == "⬅️ К задачам",
                actor_id=24680,
            )
            self.assertIn("ЗВУК · задачи", tasks.message.answer.await_args.args[0])

        asyncio.run(run())

    def test_super_admin_sets_people_needed_for_task(self):
        async def run():
            opened = SimpleNamespace(
                data="svc_tasks:open:sound",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_tasks")(opened)
            card = await self._click(
                opened.message,
                lambda button: button.text == "🟢 звук",
                actor_id=67890,
            )
            choice = await self._click(
                card.message,
                lambda button: button.text.startswith("👥 Команда"),
                actor_id=67890,
            )
            saved = await self._click(
                choice.message,
                lambda button: button.text == "👥 3–4",
                actor_id=67890,
            )
            self.assertIn("📋 звук", saved.message.answer.await_args.args[0])
            task = next(
                item for item in self.registry.list_service_tasks("sound")
                if item["name"] == "звук"
            )
            self.assertEqual((task["people_needed"], task["people_max"]), (3, 4))
            back = await self._click(
                saved.message,
                lambda button: button.text == "⬅️ К задачам",
                actor_id=67890,
            )
            self.assertIn("👥 3–4", back.message.answer.await_args.args[0])

        asyncio.run(run())

    def test_office_task_day_menu_saves_window_and_specific_day(self):
        async def run():
            opened = SimpleNamespace(
                data="svc_tasks:open:office_cleaning",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_tasks")(opened)
            task = await self._click(
                opened.message, lambda button: "уборка в офисе" in button.text,
                actor_id=67890,
            )
            day = await self._click(
                task.message, lambda button: button.text == "📅 День", actor_id=67890,
            )
            self.assertIn("› Задачи ›", day.message.answer.await_args.args[0])
            period = await self._click(
                day.message, lambda button: button.text.endswith("Период"), actor_id=67890,
            )
            second_page = await self._click(
                period.message, lambda button: button.text == "➡️", actor_id=67890,
            )
            card = await self._click(
                second_page.message, lambda button: button.text.endswith("сб–пн"), actor_id=67890,
            )
            settings = self.registry.get_readiness_settings("office_cleaning")
            self.assertEqual((settings["day_from"], settings["day_to"]), (-1, 1))
            self.assertIsNone(self.registry.list_service_tasks("office_cleaning")[0]["day_offset"])
            day = await self._click(
                card.message, lambda button: button.text == "📅 День", actor_id=67890,
            )
            specific = await self._click(
                day.message, lambda button: button.text.endswith("Конкретный день"), actor_id=67890,
            )
            # A failed Telegram deletion can leave either picker clickable.
            stale_period = second_page.message
            rejected = await self._click(
                stale_period, lambda button: button.text.endswith("сб–пн"),
                actor_id=67890,
            )
            self.assertIn("устарел", rejected.answer.await_args.args[0])
            self.assertIsNone(self.registry.list_service_tasks("office_cleaning")[0]["day_offset"])
            back = await self._click(
                specific.message, lambda button: button.text == "⬅️ К задаче",
                actor_id=67890,
            )
            chooser = await self._click(
                back.message, lambda button: button.text == "📅 День", actor_id=67890,
            )
            period = await self._click(
                chooser.message, lambda button: button.text.endswith("Период"), actor_id=67890,
            )
            rejected = await self._click(
                specific.message, lambda button: ":-3:" in (button.callback_data or ""),
                actor_id=67890,
            )
            self.assertIn("устарел", rejected.answer.await_args.args[0])
            self.assertIsNone(self.registry.list_service_tasks("office_cleaning")[0]["day_offset"])
            # Current period buttons and back navigation still work.
            await self._click(
                period.message, lambda button: button.text == "➡️", actor_id=67890,
            )
            back = await self._click(
                period.message, lambda button: button.text == "⬅️ К задаче", actor_id=67890,
            )
            chooser = await self._click(
                back.message, lambda button: button.text == "📅 День", actor_id=67890,
            )
            specific = await self._click(
                chooser.message, lambda button: button.text.endswith("Конкретный день"), actor_id=67890,
            )
            await self._click(
                specific.message, lambda button: ":-3:" in (button.callback_data or ""),
                actor_id=67890,
            )
            self.assertEqual(self.registry.list_service_tasks("office_cleaning")[0]["day_offset"], -3)
        asyncio.run(run())

    def test_service_task_difficulty_can_be_set_from_task_card(self):
        async def run():
            opened = SimpleNamespace(
                data="svc_tasks:open:broadcast",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_tasks")(opened)
            task = await self._click(
                opened.message,
                lambda button: button.text.startswith("🟢 компьютер"),
                actor_id=67890,
            )
            difficulty = await self._click(
                task.message,
                lambda button: button.text.startswith("⚖️ Сложность"),
                actor_id=67890,
            )
            selected = await self._click(
                difficulty.message,
                lambda button: button.text.endswith("3 · высокая"),
                actor_id=67890,
            )
            text = selected.message.answer.await_args.args[0]
            self.assertIn("Сложность для повторных назначений: 3 из 3", text)
            saved = next(
                item for item in self.registry.list_service_tasks("broadcast")
                if item["name"] == "Компьютер"
            )
            self.assertEqual(saved["difficulty"], 3)

        asyncio.run(run())

    def test_task_label_card_layout_and_stale_callbacks(self):
        async def open_task(service_id, label):
            callback = SimpleNamespace(
                data=f"svc_tasks:open:{service_id}",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_tasks")(callback)
            return await self._click(
                callback.message, lambda button: button.text == label, actor_id=67890,
            )

        def shown():
            return next(
                task["show_schedule_label"] for task in self.registry.list_service_tasks("sound")
                if task["name"] == "звук"
            )

        async def run():
            card = await open_task("sound", "🟢 звук")
            rows = card.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual([[button.text for button in row] for row in rows], [
                ["⏸ Выключить", "👥 Команда"],
                ["📅 День", "🔗 Связь", "⚖️ Сложность"],
                ["🏷 Обозначать: нет", "⏰ Тексты"],
                ["⬅️ К задачам", "❓ Справка"],
            ])
            rejected = await self._click(
                card.message, lambda button: button.text == "🏷 Обозначать: нет", actor_id=123,
            )
            self.assertIn("Недостаточно прав", rejected.answer.await_args.args[0])
            self.assertFalse(shown())
            changed = await self._click(
                card.message, lambda button: button.text == "🏷 Обозначать: нет", actor_id=67890,
            )
            self.assertTrue(shown())
            await self._click(
                changed.message, lambda button: button.text == "🏷 Обозначать: да", actor_id=67890,
            )
            self.assertFalse(shown())
            stale = await self._click(
                card.message, lambda button: button.text == "🏷 Обозначать: нет", actor_id=67890,
            )
            self.assertIn("экран уже устарел", stale.answer.await_args.args[0])
            fresh = await open_task("sound", "🟢 звук")
            await open_task("broadcast", "🟢 компьютер")
            stale = await self._click(
                fresh.message, lambda button: button.text == "🏷 Обозначать: нет", actor_id=67890,
            )
            self.assertIn("экран уже устарел", stale.answer.await_args.args[0])
            self.assertFalse(shown())

        asyncio.run(run())

    def test_allocation_priority_can_be_changed_from_people_settings(self):
        async def press(data):
            callback = SimpleNamespace(
                data=data,
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_readiness")(callback)
            return callback

        async def run():
            people = await press("rdy:people:sound:t")
            buttons = [
                button
                for row in people.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
            ]
            self.assertIn(
                "rdy:alloc:sound:t",
                [button.callback_data for button in buttons],
            )

            choices = await press("rdy:alloc:sound:t")
            text = choices.message.answer.await_args.args[0]
            self.assertIn("Меньше участий у каждого", text)
            self.assertIn("Сначала ответившие", text)
            self.assertIn("График «Авто» всегда", text)

            selected = await press("rdy:allocset:sound:2.t")
            self.assertEqual(
                self.registry.get_readiness_settings("sound")[
                    "allocation_priority"
                ],
                2,
            )
            self.assertIn(
                "сначала ответившие", selected.message.answer.await_args.args[0]
            )

        asyncio.run(run())

    def test_readiness_screen_settings_skip_start_and_votes(self):
        self.registry.set_group_chat(67890, "sound", -1005555, enabled=True)
        self.registry.set_responsible_contact(
            67890, "sound", "звук", "Участник опроса", 54321,
        )
        self.context.bot.send_poll = AsyncMock(return_value=SimpleNamespace(
            message_id=12, poll=SimpleNamespace(id="ready-poll"),
        ))
        self.context.bot.send_message.return_value = SimpleNamespace(
            message_id=11
        )
        handler = self.callback_handler("on_readiness")
        today = datetime.now(ZoneInfo("UTC")).date()
        year, month = (
            (today.year + 1, 1) if today.month == 12
            else (today.year, today.month + 1)
        )
        month_arg = f"{year:04d}{month:02d}"

        async def press(data, actor_id=67890):
            callback = SimpleNamespace(
                data=data,
                from_user=SimpleNamespace(id=actor_id),
                message=self.message(actor_id, ""),
                answer=AsyncMock(),
            )
            await handler(callback)
            return callback

        def buttons(callback):
            return [
                button
                for row in callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
            ]

        async def run():
            screen = await press("rdy:open:sound")
            text = screen.message.answer.await_args.args[0]
            self.assertIn("🗳 Опрос готовности", text)
            self.assertIn("🔴 выключен", text)
            self.assertIn(
                "rdy:rev:sound",
                [button.callback_data for button in buttons(screen)],
            )
            await press("rdy:rev:sound")
            self.assertTrue(
                self.registry.get_readiness_settings("sound")["reverse_poll"]
            )
            denied = await press("rdy:open:sound", actor_id=24680)
            self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])

            await press("rdy:toggle:sound")
            self.assertTrue(
                self.registry.get_readiness_settings("sound")["enabled"]
            )
            await press("rdy:dur:sound:2")
            await press("rdy:time:sound:0900")
            self.registry.set_readiness_settings(
                67890, "sound", dates_only=True,
            )
            settings = self.registry.get_readiness_settings("sound")
            self.assertEqual(
                (settings["duration_days"], settings["start_time"]), (2, "09:00")
            )

            skipped = await press(f"rdy:skip:sound:{month_arg}")
            self.assertIn("опрос не запустится",
                          skipped.message.answer.await_args.args[0])
            await press(f"rdy:unskip:sound:{month_arg}")
            started = await press(f"rdy:start:sound:{month_arg}")
            self.assertIn("✅ Опрос отправлен",
                          started.message.answer.await_args.args[0])
            self.context.bot.send_poll.assert_awaited_once()
            run = self.registry.get_readiness_run(
                "sound", f"{year:04d}-{month:02d}",
            )
            self.assertTrue(any(
                option.get("date_only") for option in run["options"]
            ))
            await press("rdy:rev:sound")
            await press("rdy:fmt:sound:tasks")
            active = await press("rdy:open:sound")
            active_text = active.message.answer.await_args.args[0]
            self.assertIn(
                "Наоборот в текущем опросе: включён — отмеченные даты "
                "недоступны",
                active_text,
            )
            self.assertIn("Варианты текущего опроса: даты + задачи", active_text)
            self.assertIn(
                "Следующий опрос: «Наоборот» выключен, варианты — даты и задачи",
                active_text,
            )
            active_buttons = [button.text for button in buttons(active)]
            self.assertIn("↔️ След. «Наоборот» выкл", active_buttons)
            self.assertIn("📋 След. варианты", active_buttons)
            again = await press(f"rdy:start:sound:{month_arg}")
            self.assertIn("⏹ Завершить", str(
                again.message.answer.await_args.kwargs["reply_markup"]
            ))

            poll_answer = [
                item.callback for item in router.poll_answer.handlers
                if item.callback.__name__ == "on_replacement_poll_answer"
            ][-1]
            await poll_answer(SimpleNamespace(
                poll_id="ready-poll", option_ids=[0, 1],
                user=SimpleNamespace(
                    id=12345, is_bot=False, username="alex",
                    first_name="Алексей", last_name=None,
                ),
            ))
            run = next(
                item for item in self.registry.list_open_readiness_runs()
                if item["poll_id"] == "ready-poll"
            )
            answers = self.registry.list_readiness_answers(run["id"])
            self.assertEqual(answers[0]["dates"], run["dates"][:2])

            stale = await press("rdy:finish:sound:200001")
            self.assertIn(
                "Экран устарел", stale.message.answer.await_args.args[0]
            )
            texts = await press("rdy:texts:sound")
            self.assertIn("📝 Тексты опроса", texts.message.answer.await_args.args[0])
            self.assertIn("❓ Вопрос опроса", texts.message.answer.await_args.args[0])
            self.assertIn("📅 Заголовок графика", texts.message.answer.await_args.args[0])
            title = await press("rdy:tplprev:sound:pub")
            self.assertIn(
                "заголовок графика в чате служения",
                title.message.answer.await_args.args[0],
            )
            self.assertIn(" утверждён", title.message.answer.await_args.args[0])
            title_edit = await press("rdy:tpledit:sound:pub")
            self.assertIn(
                "• {month} — ", title_edit.message.answer.await_args.args[0]
            )
            update = await press("rdy:tplprev:sound:pubupd")
            self.assertIn(" обновлён", update.message.answer.await_args.args[0])
            # «🔤 Фразы»: своя фраза и возврат встроенной.
            phrases = await press("rdy:phr:sound")
            self.assertIn(
                "⚪ Последний вариант в опросе: «❌ Не смогу в этом месяце»",
                phrases.message.answer.await_args.args[0],
            )
            phrase = await press("rdy:tpl:sound:ph.cant")
            self.assertNotIn(
                "Предпросмотр",
                str(phrase.message.answer.await_args.kwargs["reply_markup"]),
            )
            await press("rdy:tpledit:sound:ph.cant")
            phrase_input = self.message(67890, "🙈 В этом месяце не смогу")
            await next(
                item.callback for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_service_parameter"
            )(phrase_input)
            self.assertIn("✅ Текст сохранён", phrase_input.answer.await_args.args[0])
            self.assertEqual(
                self.registry.get_readiness_settings("sound")["phrases"],
                {"cant": "🙈 В этом месяце не смогу"},
            )
            await press("rdy:tplreset:sound:ph.cant")
            self.assertEqual(
                self.registry.get_readiness_settings("sound")["phrases"], {}
            )
            # Лимит служений в месяц для служения: готовый и «Вручную».
            limit = await press("rdy:lim:sound")
            self.assertIn(
                "Служений в месяц для всех", limit.message.answer.await_args.args[0]
            )
            await press("rdy:lim:sound:1_3")
            settings = self.registry.get_readiness_settings("sound")
            self.assertEqual((settings["month_min"], settings["month_max"]), (1, 3))
            manual = await press("rdy:lim:sound:m2")
            labels = [
                button.text for row in manual.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard for button in row
            ]
            self.assertIn("🕒 без верхней границы", labels)
            self.assertNotIn("🕒 1", labels)
            section = await press("rdy:lim:sound:2_x")
            self.assertIn(
                "🔢 Служений в месяц: от 2", section.message.answer.await_args.args[0]
            )
            await press("rdy:lim:sound:n")
            settings = self.registry.get_readiness_settings("sound")
            self.assertEqual((settings["month_min"], settings["month_max"]), (0, None))
            await press("rdy:texts:sound")
            question = await press("rdy:tplprev:sound:q")
            self.assertIn(
                "Когда можешь служить в", question.message.answer.await_args.args[0]
            )
            text_screen = await press("rdy:tpl:sound:intro")
            self.assertIn(
                "Используется встроенный текст",
                text_screen.message.answer.await_args.args[0],
            )
            with patch(
                "bot.handlers.readiness.uses_window_options",
                return_value=True,
            ), patch(
                "bot.handlers.readiness.intro_text",
                wraps=readiness.intro_text,
            ) as intro_renderer:
                preview = await press("rdy:tplprev:sound:intro")
            self.assertTrue(intro_renderer.call_args.kwargs["range_poll"])
            self.assertIn(
                "Спасибо за твое служение",
                preview.message.answer.await_args.args[0],
            )
            prompt = await press("rdy:tpledit:sound:intro")
            self.assertIn(
                "• {people} — ", prompt.message.answer.await_args.args[0]
            )
            text_handler = next(
                item.callback for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_service_parameter"
            )
            bad = self.message(67890, "Привет {name}")
            await text_handler(bad)
            self.assertIn("не поддерживается", bad.answer.await_args.args[0])
            good = self.message(67890, "Опрос {service_name} на {month}")
            await text_handler(good)
            self.assertIn("✅ Текст сохранён", good.answer.await_args.args[0])
            self.assertEqual(
                self.registry.get_readiness_settings("sound")["intro_template"],
                "Опрос {service_name} на {month}",
            )
            await press("rdy:tplreset:sound:intro")
            self.assertIsNone(
                self.registry.get_readiness_settings("sound")["intro_template"]
            )
            progress = await press(f"rdy:progress:sound:{month_arg}")
            progress_text = progress.message.answer.await_args.args[0]
            self.assertIn("Ход опроса", progress_text)
            # Ручная правка дня открывается из графика.
            section = await press("rdy:month:sound")
            self.assertIn(
                "rdy:pedit:sound:",
                str(section.message.answer.await_args.kwargs["reply_markup"]),
            )
            # Пока опрос идёт — предварительный график, без утверждения.
            draft_screen = await press(f"rdy:pprev:sound:{month_arg}")
            draft_text = draft_screen.message.answer.await_args.args[0]
            self.assertIn("⏳ Предварительный — опрос идёт", draft_text)
            self.assertIn(
                draft_text.replace("<b>", "").replace("</b>", ""),
                progress_text,
            )
            self.assertNotIn(
                "Утвердить",
                str(draft_screen.message.answer.await_args.kwargs["reply_markup"]),
            )
            # Ответивший вне состава — «➕ В состав» с выбором задач.
            add_button = next(
                button.callback_data
                for row in progress.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.text.startswith("➕")
            )
            self.assertEqual(add_button, f"rdy:addm:sound:{month_arg}.12345")
            old_month = await press("rdy:addm:sound:200001.12345")
            self.assertIn("Экран устарел",
                          old_month.message.answer.await_args.args[0])
            # Уже в составе без задач — задачи привязываются к нему, а не
            # ко второму участнику с именем из Telegram.
            self.registry.bind_service_member(
                67890, "sound", "Алексей из Списков", 12345
            )
            member_screen = await press(add_button)
            token = next(
                button.callback_data.split(":")[-1]
                for row in member_screen.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith("rdy:addms:")
            )
            stale = await press("rdy:addms:sound:old")
            self.assertIn("устарел", stale.answer.await_args.args[0])
            empty = await press(f"rdy:addms:sound:{token}")
            self.assertIn("хотя бы одну задачу",
                          empty.message.answer.await_args.args[0])
            await press(f"rdy:addmt:sound:{token}.0")
            saved = await press(f"rdy:addms:sound:{token}")
            self.assertIn("Алексей из Списков в составе",
                          saved.message.answer.await_args.args[0])
            self.assertEqual(
                [
                    member["name"]
                    for member in self.registry.list_service_members("sound")
                    if member["telegram_id"] == 12345
                ],
                ["Алексей из Списков"],
            )
            self.assertIn(12345, {
                person["telegram_id"]
                for person in self.registry.readiness_people("sound")
                if person["tasks"]
            })
            finished = await press(f"rdy:finish:sound:{month_arg}")
            self.assertIn("Опрос завершён",
                          finished.message.answer.await_args.args[0])
            self.context.bot.stop_poll.assert_awaited_once()
            confirm = await press(f"rdy:restart:sound:{month_arg}")
            self.assertIn("будут удалены",
                          confirm.message.answer.await_args.args[0])
            # Сбой отправки нового опроса — прежние ответы на месте.
            self.context.bot.send_poll.side_effect = RuntimeError("network")
            failed = await press(f"rdy:restartok:sound:{month_arg}")
            self.assertIn("прежние ответы сохранены",
                          failed.message.answer.await_args.args[0])
            kept = self.registry.get_readiness_run("sound", f"{year:04d}-{month:02d}")
            self.assertEqual(kept["poll_id"], "ready-poll")
            self.assertEqual(len(self.registry.list_readiness_answers(kept["id"])), 1)
            self.context.bot.send_poll.side_effect = None
            self.context.bot.send_poll.return_value = SimpleNamespace(
                message_id=13, poll=SimpleNamespace(id="ready-poll-2"),
            )
            restarted = await press(f"rdy:restartok:sound:{month_arg}")
            self.assertIn("Новый опрос отправлен",
                          restarted.message.answer.await_args.args[0])
            run = self.registry.list_open_readiness_runs()[0]
            self.assertEqual(run["poll_id"], "ready-poll-2")
            self.assertEqual(self.registry.list_readiness_answers(run["id"]), [])
            # Ответ Telegram потерян при перезапуске — месяц за новой
            # записью, админ видит, что проверить.
            from aiogram.exceptions import TelegramNetworkError

            self.context.bot.send_poll.side_effect = TelegramNetworkError(
                method=SimpleNamespace(), message="timeout"
            )
            lost = await press(f"rdy:restartok:sound:{month_arg}")
            self.assertIn("проверьте", lost.message.answer.await_args.args[0])
            self.assertIsNone(self.registry.get_readiness_run_by_id(run["id"]))
            self.assertEqual(
                self.registry.get_readiness_run(
                    "sound", f"{year:04d}-{month:02d}"
                )["status"],
                "closed",
            )

        self.context.bot.stop_poll = AsyncMock()
        asyncio.run(run())

    def test_custom_poll_text_previews_have_no_automatic_notes(self):
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Участник", ("звук", "сборка")),
        ]})
        self.registry.set_service_member_day(67890, "sound", "Участник", -3)
        self.registry.set_readiness_settings(
            67890, "sound", intro_template="Только мой текст.",
            question_template="Только мой вопрос.", reverse_poll=True,
            dates_only=True, hide_poll_task_names=True,
        )
        handler = self.callback_handler("on_readiness")

        async def press(data):
            callback = SimpleNamespace(
                data=data, from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""), answer=AsyncMock(),
            )
            await handler(callback)
            return callback.message.answer.await_args.args[0]

        async def run():
            for kind, expected in (("intro", "Только мой текст."), ("q", "Только мой вопрос.")):
                text = await press("rdy:tplprev:sound:" + kind)
                self.assertEqual(text.split("──────────────────\n\n", 1)[1], expected)
            overview = await press("rdy:overview:sound")
            self.assertIn("💬 Сообщение перед опросом:\nТолько мой текст.\n\n📊", overview)
            self.assertIn("📊 Опрос в Telegram:\nТолько мой вопрос.\n\n", overview)
            for extra in ("Свой день", "Режим «Наоборот»", "всем вашим задачам"):
                self.assertNotIn(extra, overview)
            self.registry.set_readiness_settings(67890, "sound", intro_template=None)
            builtin = await press("rdy:overview:sound")
            for extra in ("Свой день", "Режим «Наоборот»", "всем вашим задачам"):
                self.assertIn(extra, builtin)

        asyncio.run(run())

    def test_readiness_menu_layout_and_poll_overview_do_not_send_poll(self):
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Участник графика", ("звук",)),
        ]})
        self.context.bot.send_poll = AsyncMock()
        handler = self.callback_handler("on_readiness")

        async def press(data):
            callback = SimpleNamespace(
                data=data,
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await handler(callback)
            return callback

        async def run():
            screen = await press("rdy:open:sound")
            today = datetime.now(ZoneInfo("UTC")).date()
            target_year, target_month = readiness.target_month(today)
            target_name = month_title(target_year, target_month).split()[0]
            current_name = month_title(today.year, today.month).split()[0]
            rows = screen.message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard
            labels = [[button.text for button in row] for row in rows]
            self.assertEqual(len(labels), 8)
            self.assertEqual(labels[0], ["🟢 Включить", "👁 Обзор"])
            self.assertEqual(labels[1], [
                f"🗳 Запуск {target_name[:3].capitalize()}",
                f"⏭ Пропуск {target_name[:3].capitalize()}",
            ])
            self.assertEqual(
                labels[2], ["↔️ «Наоборот» выкл", "📝 Тексты", "📋 Варианты"]
            )
            self.assertEqual(
                labels[3], ["⏳ Срок", "🕒 Начало", "🏁 Окончание"]
            )
            self.assertEqual(
                labels[4], ["👥 Команда", "🔢 В месяц", "🔔 Напоминание"]
            )
            self.assertEqual(
                labels[5], ["📆 Дни служения", "📅 Свой день"]
            )
            self.assertEqual(
                labels[6][0], f"📋 График {current_name.capitalize()}"
            )
            self.assertEqual(
                labels[6][1],
                f"🧮 График {target_name[:3].capitalize()} (авто)",
            )
            self.assertEqual(labels[7], ["⬅️ К графику", "❓ Справка"])

            preview = await press("rdy:overview:sound")
            text = preview.message.answer.await_args.args[0]
            self.assertIn("💬 Сообщение перед опросом", text)
            self.assertIn("📊 Опрос в Telegram", text)
            self.assertIn("Когда можешь служить", text)
            self.assertIn("✅ Смогу в любые даты", text)
            self.assertIn("❌ Не смогу в этом месяце", text)
            self.assertIn("срок как при", text)
            self.assertIn(
                "При запуске вручную срок рассчитывается заново от текущего времени.",
                text,
            )
            first = date(target_year, target_month, 1)
            first_sunday = first + timedelta(days=(6 - first.weekday()) % 7)
            self.assertIn(f"• {first_sunday:%d.%m} — звук", text)
            self.assertIn("Это только предпросмотр", text)
            self.context.bot.send_poll.assert_not_awaited()

            formats = await press("rdy:format:sound")
            self.assertIn("Только даты", formats.message.answer.await_args.args[0])
            changed = await press("rdy:fmt:sound:dates")
            self.assertIn("даты + задачи", changed.message.answer.await_args.args[0])
            self.assertTrue(self.registry.get_readiness_settings("sound")["dates_only"])
            preview = await press("rdy:overview:sound")
            text = preview.message.answer.await_args.args[0]
            self.assertIn(f"• {first_sunday:%d.%m} — звук\n", text)
            self.assertIn("всем вашим задачам", text)
            await press("rdy:fmt:sound:plain")
            hidden = await press("rdy:overview:sound")
            text = hidden.message.answer.await_args.args[0]
            self.assertIn(f"• {first_sunday:%d.%m}\n", text)
            self.assertNotIn(f"• {first_sunday:%d.%m} — звук", text)
            await press("rdy:fmt:sound:dates")
            self.registry.set_service_task_enabled(67890, "sound", "сборка", False)
            preview = await press("rdy:overview:sound")
            text = preview.message.answer.await_args.args[0]
            self.assertIn(f"• {first_sunday:%d.%m}\n", text)
            self.assertNotIn(f"• {first_sunday:%d.%m} — звук", text)
            self.assertNotIn("Одна дата относится", text)
            self.context.bot.send_poll.assert_not_awaited()
            self.registry.set_readiness_settings(
                67890, "sound", day_from=-3, day_to=1,
            )
            card = await press("rdy:open:sound")
            self.assertIn("📋 Варианты: диапазоны", card.message.answer.await_args.args[0])
            formats = await press("rdy:format:sound")
            self.assertIn("периоды автоматически", formats.message.answer.await_args.args[0])
            format_buttons = [
                button.callback_data
                for row in formats.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard for button in row
            ]
            self.assertEqual(format_buttons, ["rdy:days:sound", "rdy:open:sound"])
            stale = await press("rdy:fmt:sound:tasks")
            self.assertIn("Формат изменился", stale.answer.await_args.args[0])
            self.assertTrue(self.registry.get_readiness_settings("sound")["dates_only"])
            self.registry.set_readiness_settings(
                67890, "sound", day_from=0, day_to=0,
            )
            self.registry.set_service_task_enabled(67890, "sound", "сборка", True)
            await press("rdy:fmt:sound:tasks")

            self.registry.sync_service_rosters({"sound": [
                RosterMember("Участник графика", ("звук", "сборка", "спевка")),
            ]})
            self.registry.set_service_task_enabled(67890, "sound", "спевка", True)
            overflow = await press("rdy:overview:sound")
            overflow_text = overflow.message.answer.await_args.args[0]
            self.assertIn("Telegram допускает не более 12", overflow_text)
            self.assertIn("📊 Опрос в Telegram", overflow_text)
            self.assertIn(" — спевка", overflow_text)
            overflow_rows = overflow.message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard
            self.assertFalse(any(
                b.text == "🏠 В начало" for row in overflow_rows for b in row
            ))
            failed = await press(
                f"rdy:start:sound:{target_year:04d}{target_month:02d}"
            )
            failed_rows = failed.message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard
            self.assertFalse(any(
                b.text == "🏠 В начало" for row in failed_rows for b in row
            ))
            self.context.bot.send_poll.assert_not_awaited()

            month_arg = f"{target_year:04d}{target_month:02d}"
            skipped = await press(f"rdy:skip:sound:{month_arg}")
            skipped_rows = skipped.message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard
            self.assertEqual(
                [button.callback_data for button in skipped_rows[1]],
                [f"rdy:unskip:sound:{month_arg}"],
            )
            restored = await press(f"rdy:unskip:sound:{month_arg}")
            restored_rows = restored.message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard
            self.assertEqual(
                restored_rows[1][0].callback_data,
                f"rdy:start:sound:{month_arg}",
            )
            self.context.bot.send_poll.assert_not_awaited()

        asyncio.run(run())

    def test_publication_review_does_not_clear_new_request_during_menu_cleanup(self):
        actor = 67890
        self.context.report_url = "https://example.invalid/reports/"
        self.registry.set_group_chat(actor, "sound", -20002, enabled=True)
        self.registry.import_excel_plan(
            actor, "sound", "2027-01", dates=["2027-01-03"],
            tasks=[{"name": "звук", "needed": 1}],
            slots={"2027-01-03": {"звук": ["Анна"]}}, days={},
        )
        version = self.registry.schedule_plan_version(self.registry.get_schedule_plan("sound", "2027-01"))
        handler = self.callback_handler("on_schedule_publication")
        state = inspect.getclosurevars(handler).nonlocals

        async def run(stage):
            newer = {"operation": "schedule_publication", "token": "new-preview"}
            state["pending_inputs"][actor] = {"menu_message_id": 41, "menu_chat_id": actor}
            state["nav_state"][actor] = {"screen": 41, "shown": False, "helpers": []}

            async def navigate(*args, **kwargs):
                state["pending_inputs"][actor] = newer
                if stage != "source":
                    state["nav_state"][actor]["screen"] = 42

            message = self.message(actor, "/start send_202701_sound" if stage == "start" else "")
            message.message_id = 41
            target = "clean_previous_message" if stage == "source" else "clean_previous_message_by_id"
            with patch(f"bot.handlers.{target}", side_effect=navigate) as cleanup:
                if stage == "start":
                    await self.message_handler("on_start")(message)
                else:
                    cb = SimpleNamespace(
                        data=f"spub:review:sound:202701.{version[:12]}", from_user=message.from_user,
                        message=message, answer=AsyncMock(),
                    )
                    await handler(cb)
                    cb.answer.assert_awaited_once()
                cleanup.assert_awaited_once()
            self.assertIs(state["pending_inputs"].get(actor), newer)
            message.answer.assert_not_awaited()

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 4, 12, tzinfo=ZoneInfo("UTC"))
            for stage in ("pending", "source", "start"):
                with self.subTest(stage=stage):
                    asyncio.run(run(stage))

    def test_publication_compose_third_month_note_and_template(self):
        from tests.test_max_api import mock_max

        actor = 67890
        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(actor, "sound"), -9001, "Команда",
        )
        self.registry.set_readiness_settings(actor, "sound", plan_common_template="Общий текст на {month}")
        self.registry.set_group_chat(actor, "sound", -20002, enabled=True)
        self.registry.import_excel_plan(
            actor, "sound", "2027-02", dates=["2027-02-07"],
            tasks=[{"name": "звук", "needed": 1, "max": 1}],
            slots={"2027-02-07": {"звук": ["Анна"]}}, days={},
        )

        def buttons(message):
            markup = message.answer.await_args.kwargs["reply_markup"]
            return {button.text: button.callback_data for row in markup.inline_keyboard for button in row}

        async def press(data, source=None, target=None):
            message = self.message(actor, "")
            if source is not None:
                message.message_id = source
            if target is not None:
                message.answer.return_value = SimpleNamespace(message_id=target)
            cb = SimpleNamespace(data=data, from_user=message.from_user, message=message, answer=AsyncMock())
            await self.callback_handler("on_schedule_publication")(cb)
            return message

        async def enter(text):
            message = self.message(actor, text)
            await self.message_handler("on_service_parameter")(message)
            return message

        async def run():
            await client.deliver(self.registry, MagicMock())
            session.request.reset_mock()
            first = await press("spub:months:sound:202702")
            self.assertNotIn("Выберите месяц", first.answer.await_args.args[0])
            await press(buttons(first)["➕ Свой текст"])
            rejected = await enter("Д" * 801)
            self.assertIn("800", rejected.answer.await_args.args[0])
            draft = await enter("Проверка")
            cleared = await press(buttons(draft)["🗑 Удалить свой текст"])
            self.assertIn("Свой текст — не добавлен", cleared.answer.await_args.args[0])
            stale = await press(buttons(draft)["👁 Предпросмотр"])
            stale.answer.assert_not_awaited()
            await press(buttons(cleared)["➕ Свой текст"])
            edited = await enter("Приходите заранее.")
            self.assertIn("Приходите заранее.", edited.answer.await_args.args[0])
            settings = await press(buttons(edited)["⚙️ Вид отправки"], target=104)
            delayed = await press(buttons(edited)["🗑 Удалить свой текст"], source=103)
            delayed.answer.assert_not_awaited()
            back = await press(buttons(settings)["⬅️ Назад"])
            self.assertIn("Приходите заранее.", back.answer.await_args.args[0])
            await press(buttons(back)["✏️ Шаблон заголовка"])
            ready = await enter("План на {month}")
            self.assertIn("План на февраль 2027", ready.answer.await_args.args[0])
            self.assertEqual(ready.answer.await_args.args[0].count("Общий текст на февраль 2027"), 1)
            preview = await press(buttons(ready)["👁 Предпросмотр"])
            body = preview.answer.await_args.args[0]
            prefix = "План на февраль 2027\n\nОбщий текст на февраль 2027\n\nПриходите заранее."
            self.assertIn(prefix, body)
            self.assertEqual(body.count("Общий текст на февраль 2027"), 1)
            self.assertEqual(body.count("Приходите заранее."), 1)
            self.assertIn("Анна", body)
            self.context.bot.send_message.assert_not_awaited()
            session.request.assert_not_called()
            self.context.bot.send_message.return_value = SimpleNamespace(message_id=500)
            await press(buttons(preview)["📤 Отправить"])
            [telegram] = [c.args[1] for c in self.context.bot.send_message.await_args_list if c.args[0] == -20002]
            await client.deliver(self.registry, MagicMock())
            [max_post] = [c.kwargs["json"]["text"] for c in session.request.call_args_list]
            self.assertIn(prefix, max_post)
            self.assertIn(prefix.replace("План на февраль 2027", "<b>План на февраль 2027</b>"), telegram)
            for posted in (telegram, max_post):
                self.assertEqual(posted.count("Приходите заранее."), 1)
                self.assertEqual(posted.count("Общий текст на февраль 2027"), 1)
            fresh = await press("spub:months:sound:202701")
            self.assertNotIn("Приходите заранее.", fresh.answer.await_args.args[0])
            self.assertEqual(self.registry.get_readiness_settings("sound")["plan_title_template"],
                             "План на {month}")

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 27, 9, tzinfo=ZoneInfo("UTC"))
            asyncio.run(run())

    def test_retry_max_keeps_png_and_note_without_reposting_to_telegram(self):
        self._check_publication_retry(failed="MAX", mode="png")

    def test_retry_max_does_not_edit_telegram_after_partial_failure(self):
        self._check_publication_retry(failed="MAX", mode="text", policy="edit")

    def test_retry_telegram_keeps_text_and_note_without_reposting_to_max(self):
        self._check_publication_retry(failed="Telegram", mode="text")

    def _check_publication_retry(self, *, failed, mode, policy="new"):
        from tests.test_max_api import mock_max

        actor = 67890
        client, session, response = mock_max()
        client.upload_image = AsyncMock(return_value="image-token")
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(actor, "sound"), -9001, "Команда",
        )
        self.registry.set_group_chat(actor, "sound", -20002, enabled=True)
        self.registry.set_schedule_publication_format(actor, "sound", mode)
        self.registry.set_schedule_publication_policy(actor, "sound", "update", policy)
        self.registry.set_readiness_settings(actor, "sound", plan_common_template="Сверьте даты за {month}")
        self.registry.import_excel_plan(
            actor, "sound", "2027-02", dates=["2027-02-07"],
            tasks=[{"name": "звук", "needed": 1, "max": 1}],
            slots={"2027-02-07": {"звук": ["Анна"]}}, days={},
        )
        bot = self.context.bot
        bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=500))
        bot.send_message.return_value = SimpleNamespace(message_id=501)
        bot.pin_chat_message = AsyncMock()
        bot.edit_message_text = AsyncMock()

        async def click(message, label):
            return (await self._click(message, lambda b: b.text == label, actor_id=actor)).message

        async def run():
            await client.deliver(self.registry, MagicMock())
            session.request.reset_mock()
            message = self.message(actor, "")
            await self.callback_handler("on_schedule_publication")(SimpleNamespace(
                data="spub:months:sound:202702", from_user=message.from_user, message=message, answer=AsyncMock(),
            ))
            await click(message, "➕ Свой текст")
            note = self.message(actor, "Встречаемся в 9.")
            await self.message_handler("on_service_parameter")(note)
            preview = await click(note, "👁 Предпросмотр")
            if failed == "MAX":
                response.status = 400
            else:
                bot.send_message.side_effect = OSError("Telegram offline")
            # The retry must retain the attempted format even if the service default changed.
            self.registry.set_schedule_publication_format(actor, "sound", "text" if mode == "png" else "png")
            retry = await click(preview, "📤 Отправить")
            body = retry.answer.await_args.args[0]
            self.assertIn(f"{failed}: график не доставлен", body)
            self.assertIn("Свой текст — Встречаемся в 9.", body)
            self.assertIn("Формат отправки — " + ("картинка" if mode == "png" else "текст"), body)
            self.assertFalse(any(data.startswith("spub:send:") for data in self.callback_data_list(retry)))
            self.assertIn("это будет новая отправка", body)
            self.assertEqual("с исходным заголовком" in body, failed == "MAX")
            session.request.assert_called_once()
            response.status = 200
            bot.send_message.side_effect = None
            settings = await click(retry, "⚙️ Вид отправки")
            retry = await click(settings, "⬅️ Назад")
            fresh = await click(retry, "👁 Предпросмотр")
            self.assertIn("Сверьте даты за февраль 2027\n\nВстречаемся в 9.", fresh.answer.await_args.args[0])
            self.assertEqual("График будет отправлен картинкой" in fresh.answer.await_args.args[0], mode == "png")
            self.assertEqual("с исходным заголовком" in fresh.answer.await_args.args[0], failed == "MAX")
            session.request.assert_called_once()
            self.assertEqual(bot.send_message.await_count + bot.send_photo.await_count, 1)
            done = await click(fresh, "📤 Подтвердить отправку")
            bot.edit_message_text.assert_not_awaited()
            self.assertIn("График отправлен в чат служения", done.answer.await_args.args[0])
            self.assertEqual(session.request.call_count, 2 if failed == "MAX" else 1)
            self.assertEqual(bot.send_photo.await_count, int(mode == "png"))
            self.assertEqual(bot.send_message.await_count, int(mode == "text") + int(failed == "Telegram"))
            self.assertEqual(session.request.call_args.kwargs["json"]["text"].count("Встречаемся в 9."), 1)
            telegram = bot.send_photo.await_args.kwargs["caption"] if mode == "png" else bot.send_message.await_args.args[1]
            self.assertEqual(telegram.count("Встречаемся в 9."), 1)
            self.assertNotIn("Встречаемся в 9.", (await click(done, "📤 Отправить")).answer.await_args.args[0])

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 27, 9, tzinfo=ZoneInfo("UTC"))
            asyncio.run(run())

    def test_preview_rechecks_access_after_loading_chat_title(self):
        actor = 24680
        self.registry.add_service_admin(67890, "sound", actor)
        self.registry.set_group_chat(67890, "sound", -20002, enabled=True)
        self.registry.import_excel_plan(
            67890, "sound", "2027-02", dates=["2027-02-07"],
            tasks=[{"name": "звук", "needed": 1, "max": 1}],
            slots={"2027-02-07": {"звук": ["Анна"]}}, days={},
        )

        async def revoke(chat_id):
            self.registry.remove_service_admin(67890, "sound", actor)
            return SimpleNamespace(title="Private chat")

        self.context.bot.get_chat = AsyncMock(side_effect=revoke)
        message = self.message(actor, "")
        cb = SimpleNamespace(data="spub:open:sound:202702", from_user=message.from_user,
                             message=message, answer=AsyncMock())
        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 27, 9, tzinfo=ZoneInfo("UTC"))
            asyncio.run(self.callback_handler("on_schedule_publication")(cb))
        self.context.bot.get_chat.assert_awaited_once()
        message.answer.assert_not_awaited()

    def test_png_preview_warns_about_long_caption_only_for_telegram(self):
        actor = 67890
        self.registry.set_group_chat(actor, "sound", -20002, enabled=True)
        self.registry.set_schedule_publication_format(actor, "sound", "png")
        self.registry.set_readiness_settings(
            actor, "sound", plan_title_template="З" * 300, plan_common_template="Всем привет!",
        )
        self.registry.import_excel_plan(
            actor, "sound", "2027-02", dates=["2027-02-07"],
            tasks=[{"name": "звук", "needed": 1, "max": 1}],
            slots={"2027-02-07": {"звук": ["Анна"]}}, days={},
        )

        def buttons(message):
            markup = message.answer.await_args.kwargs["reply_markup"]
            return {button.text: button.callback_data for row in markup.inline_keyboard for button in row}

        async def press(data):
            message = self.message(actor, "")
            cb = SimpleNamespace(data=data, from_user=message.from_user, message=message, answer=AsyncMock())
            await self.callback_handler("on_schedule_publication")(cb)
            return message

        async def preview(note):
            composer = await press("spub:months:sound:202702")
            await press(buttons(composer)["➕ Свой текст"])
            message = self.message(actor, note)
            await self.message_handler("on_service_parameter")(message)
            screen = await press(buttons(message)["👁 Предпросмотр"])
            body = screen.answer.await_args.args[0]
            self.assertIn(f"Всем привет!\n\n{note}", body)
            self.assertEqual(body.count("Всем привет!"), 1)
            return body

        async def run():
            warning = "В Telegram часть подписи придёт отдельным сообщением"
            note = "А" * 800
            self.assertNotIn(warning, await preview("Короткий абзац"))
            telegram = await preview(note)
            self.assertIn("Чат служения", telegram)
            self.assertIn(warning, telegram)
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(actor, "sound"), -9001, "Команда",
            )
            self.registry.set_group_chat(actor, "sound", None, enabled=True)
            max_only = await preview(note)
            self.assertIn("MAX · «Команда»", max_only)
            self.assertNotIn(warning, max_only)

        with (
            patch("bot.handlers.datetime", wraps=datetime) as clock,
            patch("bot.handlers.schedule_plan.plan_png", return_value=b"PNG"),
        ):
            clock.now.return_value = datetime(2026, 12, 27, 9, tzinfo=ZoneInfo("UTC"))
            asyncio.run(run())

    def test_graph_publication_previews_approved_month_and_requires_fresh_confirmation(self):
        async def press(data, handler="on_schedule_publication", actor=67890, *, answer_errors=None, message_id=None, source_id=None):
            callback = SimpleNamespace(
                data=data, from_user=SimpleNamespace(id=actor),
                message=self.message(actor, ""), answer=AsyncMock(),
            )
            if message_id is not None:
                callback.message.answer.return_value = SimpleNamespace(message_id=message_id)
            if source_id is not None:
                callback.message.message_id = source_id
            if answer_errors is not None:
                callback.message.answer.side_effect = answer_errors
            await self.callback_handler(handler)(callback)
            return callback

        def buttons(callback):
            markup = callback.message.answer.await_args.kwargs["reply_markup"]
            return {button.text: button.callback_data for row in markup.inline_keyboard for button in row}

        async def run():
            self.registry.set_group_chat(67890, "sound", -20002, enabled=True)
            self.context.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=31))
            self.context.bot.pin_chat_message = AsyncMock()
            self.context.bot.edit_message_text = AsyncMock()
            screen = await press("rdy:month:sound", "on_readiness")
            publish_menu = await press(buttons(screen)["📤 Отправить"])
            actions = buttons(publish_menu)
            self.assertIn("› График › ноябрь 2026 › Отправить", publish_menu.message.answer.await_args.args[0])
            self.assertIn("Формат отправки — текст.", publish_menu.message.answer.await_args.args[0])
            markup = publish_menu.message.answer.await_args.kwargs["reply_markup"]
            self.assertEqual([[button.text for button in row] for row in markup.inline_keyboard], [
                ["👁 Предпросмотр"], ["✏️ Шаблон заголовка", "➕ Свой текст"],
                ["⚙️ Вид отправки"], ["⬅️ К графику", "❓ Справка"],
            ])
            help_screen = await press(actions["❓ Справка"])
            self.assertIn("› Отправить › Справка", help_screen.message.answer.await_args.args[0])
            self.assertEqual(buttons(help_screen)["⬅️ Назад"], buttons(screen)["📤 Отправить"])
            # Existing month-specific buttons in older dialogs remain supported.
            current = "spub:open:sound:202611"
            december_open = "spub:open:sound:202612"
            empty = await press(current)
            self.assertIn("Утверждённого графика", empty.message.answer.await_args.args[0])
            self.assertNotIn("📤 Отправить", buttons(empty))
            empty_next = await press(december_open)
            self.assertEqual(buttons(empty_next)["⬅️ К графику"], "rdy:month:sound:202612.0")

            dates = ["2026-11-01", "2026-11-29"]
            tasks = [{"name": "звук", "needed": 1, "max": 1}]
            for name in ("Алексей", "Борис"):
                self.registry.set_responsible_contact(67890, "sound", "звук", name, 501 if name == "Алексей" else 502)
            def approve(name, month="2026-11", month_dates=None):
                month_dates = month_dates or dates
                slots = {day: {"звук": [name]} for day in month_dates}
                self.registry.import_excel_plan(
                    67890, "sound", month, dates=month_dates, tasks=tasks, slots=slots, days={},
                )
            approve("Алексей")
            with patch.object(schedule_plan, "approved_publication_preview", return_value="Данные\n" * 800):
                paged = await press(current)
            with patch.object(self.registry, "is_super_admin", side_effect=[True, False]):
                revoked = await press(buttons(paged)["➡️ Далее"])
            revoked.message.answer.assert_not_awaited()
            self.registry.add_service_admin(67890, "sound", 24680)
            temporary = await press(current, actor=24680)

            async def revoke_after_publish(*args, **kwargs):
                self.registry.remove_service_admin(67890, "sound", 24680)
                return {"publication_edited": False, "pinned": True, "max_failed": True}

            with patch("bot.handlers.schedule_plan.publish", side_effect=revoke_after_publish):
                result = await press(buttons(temporary)["📤 Отправить"], actor=24680)
            outcome = result.message.answer.await_args.args[0]
            self.assertIn("MAX", outcome)
            self.assertNotIn("Алексей", outcome)
            preview = await press(current)
            self.assertIn("29.11", preview.message.answer.await_args.args[0])
            self.context.bot.send_message.assert_not_awaited()
            self.context.bot.pin_chat_message.assert_not_awaited()
            denied = await press(buttons(preview)["📤 Отправить"], actor=24680)
            self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])
            approve("Борис")
            await press(buttons(preview)["📤 Отправить"])
            self.context.bot.send_message.assert_not_awaited()
            preview = await press(current)
            self.assertIn("Борис", preview.message.answer.await_args.args[0])
            confirm = buttons(preview)["📤 Отправить"]
            await press(confirm)
            await press(confirm)
            self.context.bot.send_message.assert_awaited_once()
            self.assertEqual(self.context.bot.send_message.await_args.args[0], -20002)
            updated = await press(current)
            await press(buttons(updated)["🔄 Обновить в чате"])
            self.context.bot.send_message.assert_awaited_once()
            self.assertEqual(self.context.bot.edit_message_text.await_args.kwargs["message_id"], 31)
            approve("Алексей", "2026-12", ["2026-12-06", "2026-12-27"])
            december = await press(december_open)
            self.assertIn("27.12", december.message.answer.await_args.args[0])
            self.assertIn("📤 Отправить", buttons(december))
            self.assertEqual(buttons(december)["⬅️ К графику"], "rdy:month:sound:202612.0")
            self.context.bot.send_message.assert_awaited_once()
            december_message_id = 32
            self.context.bot.send_message.return_value = SimpleNamespace(message_id=december_message_id)
            sent = await press(buttons(december)["📤 Отправить"])
            self.assertIn("декабрь 2026", sent.message.answer.await_args.args[0])
            help_screen = await press(buttons(sent)["❓ Справка"], "on_readiness")
            returned = await press(buttons(help_screen)["⬅️ К графику"], "on_readiness")
            self.assertIn("декабрь 2026", returned.message.answer.await_args.args[0])

            december = await press(december_open)
            fallback = await press(
                buttons(december)["🔄 Обновить в чате"],
                answer_errors=[RuntimeError("admin dialog failed"), None],
            )
            self.context.debug_logger.exception.assert_any_call(
                "Не удалось открыть график после публикации",
            )
            result = fallback.message.answer.await_args.args[0]
            self.assertIn("График обновлён в чате служения", result)
            self.assertIn("Не удалось открыть график", result)
            self.assertEqual(self.context.bot.send_message.await_count, 2)

            december = await press(december_open)
            newer = None

            async def open_newer_screen(message, logger, **kwargs):
                nonlocal newer
                if message.chat.id == 67890 and newer is None:
                    with patch("bot.handlers.clean_previous_message", new=AsyncMock()):
                        newer = await press("rdy:graphhelp:sound:202612.0", "on_readiness")

            with (
                patch("bot.handlers.schedule_plan.publish", side_effect=ValueError("old failure")),
                patch("bot.handlers.clean_previous_message", side_effect=open_newer_screen),
            ):
                failed = await press(buttons(december)["🔄 Обновить в чате"])
            failed.message.answer.assert_awaited_once_with("⚠️ old failure", parse_mode=None)
            self.assertIn("Справка", newer.message.answer.await_args.args[0])

            december = await press(december_open)

            async def publish_and_leave(*args, **kwargs):
                nonlocal newer
                newer = await press("rdy:graphhelp:sound:202612.0", "on_readiness")
                return {"publication_edited": True, "pinned": True}

            with patch("bot.handlers.schedule_plan.publish", side_effect=publish_and_leave):
                sent = await press(buttons(december)["🔄 Обновить в чате"])
            sent.message.answer.assert_awaited_once_with(
                "✅ График обновлён в чате служения", parse_mode=None,
            )
            self.assertIn("Справка", newer.message.answer.await_args.args[0])
            newer = await press(buttons(newer)["⬅️ К графику"], "on_readiness")

            settings = await press(buttons(newer)["⚙️ Вид"])
            markup = settings.message.answer.await_args.kwargs["reply_markup"]
            self.assertEqual([[button.text for button in row] for row in markup.inline_keyboard], [
                ["✅ Текст", "Картинка"],
                ["Показать изменения · да"],
                ["Обновление · Редактировать сообщение"],
                ["При смене вида · Заменить"],
                ["⬅️ Назад", "❓ Справка"],
            ])
            policy = await press(buttons(settings)["При смене вида · Заменить"])
            changed_policy = await press(buttons(policy)["Добавить"])
            self.assertIn("При смене вида · Добавить", buttons(changed_policy))
            self.assertEqual(self.registry.get_service("kitchen")["schedule_publication_switch"], "replace")
            policy = await press(buttons(changed_policy)["При смене вида · Добавить"])
            settings = await press(buttons(policy)["Заменить"])
            help_screen = await press(buttons(settings)["❓ Справка"])
            self.assertIn("› Вид отправки › Справка", help_screen.message.answer.await_args.args[0])
            self.assertEqual(buttons(help_screen)["⬅️ Назад"], buttons(newer)["⚙️ Вид"])
            changed = await press(next(data for data in buttons(settings).values()
                                       if data.endswith(".png")))
            self.assertIn("✅ Картинка", buttons(changed))
            self.assertEqual(self.registry.get_service("sound")["schedule_publication_format"], "png")

            self.registry.set_readiness_settings(
                67890, "sound",
                plan_update_template="График на {month} обновлён\nУведомления настроены.",
            )
            self.context.bot.send_document.reset_mock()
            self.context.bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=55))
            self.context.bot.edit_message_media = AsyncMock()
            closed = await press(december_open, message_id=9300)
            services = self.message(67890, "/services")
            services.answer.return_value = SimpleNamespace(message_id=9301)
            await self.message_handler("on_services")(services)
            with patch("bot.handlers.schedule_plan.publish", new=AsyncMock()) as publish:
                stale = await press(buttons(closed)["🔄 Обновить в чате"], source_id=9300)
                self.assertIn("Откройте предпросмотр заново", stale.answer.await_args.args[0])
                stale.message.answer.assert_not_awaited()
                publish.assert_not_awaited()

            active = await press(december_open, message_id=9302)

            @asynccontextmanager
            async def navigate_while_waiting(service_id):
                services = self.message(67890, "/services")
                services.answer.return_value = SimpleNamespace(message_id=9303)
                await self.message_handler("on_services")(services)
                yield

            with (
                patch.object(readiness, "service_lock", side_effect=navigate_while_waiting),
                patch("bot.handlers.schedule_plan.publish", new=AsyncMock()) as publish,
            ):
                delayed = await press(buttons(active)["🔄 Обновить в чате"], source_id=9302)
                delayed.message.answer.assert_not_awaited()
                publish.assert_not_awaited()

            png_preview = await press(december_open, message_id=9304)
            destination, preview_file = self.context.bot.send_document.await_args.args
            state = inspect.getclosurevars(self.callback_handler("on_schedule_publication")).nonlocals
            preview_state = state["pending_inputs"][67890]
            self.assertNotIn(preview_file.data, preview_state.values())
            self.assertEqual(len(preview_state["png_digest"]), 32)
            self.assertEqual(destination, 67890)
            self.assertTrue(preview_file.data.startswith(b"\x89PNG\r\n\x1a\n"))
            await press(buttons(png_preview)["🔄 Обновить в чате"], source_id=9304)
            self.context.bot.send_photo.assert_not_awaited()
            conversion = self.context.bot.edit_message_media.await_args.kwargs
            self.assertEqual((conversion["chat_id"], conversion["message_id"]), (-20002, december_message_id))
            self.assertEqual(conversion["media"].media.data, preview_file.data)
            self.assertEqual(conversion["media"].caption,
                             "График на декабрь 2026 обновлён\nУведомления настроены.")
            self.assertTrue(all(
                call.args[0] == 67890 for call in self.context.bot.send_document.await_args_list
            ))
            plan = self.registry.get_schedule_plan("sound", "2026-12")
            self.assertEqual((plan["publication_format"], plan["message_ids"]), ("png", [december_message_id]))

            png_preview = await press(december_open)
            await press(buttons(png_preview)["🔄 Обновить в чате"])
            edit = self.context.bot.edit_message_media.await_args.kwargs
            self.assertEqual(edit["message_id"], december_message_id)
            self.assertEqual(edit["media"].type, "photo")
            self.assertEqual(edit["media"].media.data, preview_file.data)
            self.assertEqual(edit["media"].caption, conversion["media"].caption)

            self.context.bot.edit_message_media.side_effect = TelegramBadRequest(
                method=None, message="message to edit not found",
            )
            self.context.bot.send_photo.return_value = SimpleNamespace(message_id=56)
            self.registry.set_readiness_settings(
                67890, "sound", plan_title_template="График на {month}\nУведомления настроены.",
            )
            settings = await press(buttons(newer)["⚙️ Вид"], message_id=9401)
            disable_changes = buttons(settings)["Показать изменения · да"]
            settings = await press(disable_changes, source_id=9401, message_id=9402)
            self.assertIn("Показать изменения · нет", buttons(settings))
            self.assertTrue(self.registry.get_service("kitchen")["schedule_publication_show_changes"])
            png_preview = await press(december_open)
            self.assertIn("График на декабрь 2026\nУведомления настроены.",
                          png_preview.message.answer.await_args.args[0])
            await press(buttons(png_preview)["🔄 Обновить в чате"])
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-12")["message_ids"], [56])
            self.assertEqual(self.context.bot.send_photo.await_count, 1)
            self.context.bot.delete_message.assert_any_await(-20002, december_message_id)
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11")["message_ids"], [31])
            self.assertEqual(self.context.bot.send_photo.await_args.kwargs["caption"],
                             "График на декабрь 2026\nУведомления настроены.")
            settings = await press(buttons(newer)["⚙️ Вид"], message_id=9403)
            await press(buttons(settings)["Показать изменения · нет"], source_id=9403)
            await press("rdy:month:sound:202612.0", "on_readiness", message_id=9404)
            active_graph = state["pending_inputs"][67890]
            stale = await press(disable_changes, source_id=9401)
            self.assertIn("Откройте настройки отправки заново", stale.answer.await_args.args[0])
            self.assertTrue(self.registry.get_service("sound")["schedule_publication_show_changes"])
            self.assertIs(state["pending_inputs"][67890], active_graph)
            with patch("bot.handlers.datetime", wraps=datetime) as december_clock:
                december_clock.now.return_value = datetime(2026, 12, 3, 9, tzinfo=ZoneInfo("UTC"))
                december_menu = await press("spub:months:sound:202612")
                self.assertNotIn("Январь", buttons(december_menu))
                self.assertIn("Формат отправки — картинка.", december_menu.message.answer.await_args.args[0])
                sends_before = self.context.bot.send_message.await_count
                settings = await press(buttons(december_menu)["⚙️ Вид отправки"], message_id=9501)
                help_screen = await press(buttons(settings)["❓ Справка"])
                settings = await press(buttons(help_screen)["⬅️ Назад"], message_id=9502)
                settings = await press(buttons(settings)["Текст"], source_id=9502)
                december_menu = await press(buttons(settings)["⬅️ Назад"])
                self.assertNotIn("Январь", buttons(december_menu))
                self.assertEqual(buttons(december_menu)["⬅️ К графику"], "rdy:month:sound:202612.0")
                self.assertIn("Формат отправки — текст.", december_menu.message.answer.await_args.args[0])
                self.assertEqual(self.registry.get_service("kitchen")["schedule_publication_format"], "text")
                text_preview = await press(buttons(december_menu)["👁 Предпросмотр"])
                self.assertIn("Алексей", text_preview.message.answer.await_args.args[0])
                self.assertEqual(self.context.bot.send_message.await_count, sends_before)

            self.registry.set_schedule_publication_format(67890, "sound", "text")
            self.registry.set_schedule_publication_policy(67890, "sound", "switch", "add")
            self.context.bot.send_message.return_value = SimpleNamespace(message_id=57)
            add_text = await press(december_open)
            self.assertIn("Прежний формат останется в чате", add_text.message.answer.await_args.args[0])
            await press(buttons(add_text)["📤 Отправить"])
            both = self.registry.get_schedule_plan("sound", "2026-12")
            self.assertEqual(both["message_ids"], [57])
            self.assertEqual(both["additional_publication"]["message_ids"], [56])

            approve("Борис", "2026-12", ["2026-12-06", "2026-12-27"])
            self.context.bot.edit_message_media.side_effect = None
            self.context.bot.edit_message_media.reset_mock()
            both_preview = await press(december_open)
            both_text = both_preview.message.answer.await_args.args[0]
            self.assertIn("Обновятся текст и картинка", both_text)
            self.assertIn("Борис", both_text)
            await press(buttons(both_preview)["🔄 Обновить в чате"])
            self.assertEqual(self.context.bot.edit_message_text.await_args.kwargs["message_id"], 57)
            self.assertEqual(self.context.bot.edit_message_media.await_args.kwargs["message_id"], 56)

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 30, 9, tzinfo=ZoneInfo("UTC"))
            asyncio.run(run())

    def test_repeated_graph_settings_transitions_remove_preview_files(self):
        async def run():
            actor = 67890
            menu_ids = iter(range(1000, 1100))
            file_ids = iter(range(2000, 2100))
            shown_screens = {}
            self.context.bot.send_document.side_effect = lambda *a, **kw: SimpleNamespace(
                message_id=next(file_ids)
            )

            async def press(handler, data, source_id, *, answer_errors=None):
                message = self.message(actor, "")
                message.message_id = source_id
                message.delete = AsyncMock()
                message.answer.return_value = SimpleNamespace(message_id=next(menu_ids))
                if answer_errors is not None:
                    message.answer.side_effect = answer_errors
                await self.callback_handler(handler)(SimpleNamespace(
                    data=data, from_user=SimpleNamespace(id=actor),
                    message=message, answer=AsyncMock(),
                ))
                if message.answer.await_count:
                    shown_screens[message.answer.return_value.message_id] = message.answer.await_args.args[0]
                return message.answer.return_value.message_id

            month = datetime.now(self.context.timezone).strftime("%Y%m")
            source = 100
            for index in range(12):
                service = ("sound", "kitchen", "office_cleaning")[index % 3]
                graph = await press("on_readiness", f"rdy:month:{service}:{month}.0", source)
                self.assertEqual(self.context.bot.send_document.await_count, index)
                await asyncio.gather(*(
                    press("on_graph_png", f"gpng:{service}:{month}", graph) for _ in range(2)
                ))
                self.assertEqual(self.context.bot.send_document.await_count, index + 1)
                source = await press("on_schedule_publication", f"spub:settings:{service}:{month}", graph)
                mode = "png" if index % 2 else "text"
                source = await press("on_schedule_publication", f"spub:set:{service}:{month}.{mode}", source)
                self.assertEqual(self.registry.get_service(service)["schedule_publication_format"], mode)
                self.context.bot.delete_message.assert_any_await(chat_id=actor, message_id=2000 + index)
                await press("on_graph_png", f"gpng:{service}:{month}", graph)
                self.assertEqual(self.context.bot.send_document.await_count, index + 1)

            started = asyncio.Event()
            finish = asyncio.Event()

            async def upload_then_leave(*args, **kwargs):
                started.set()
                await finish.wait()
                return SimpleNamespace(message_id=2099)

            graph = await press("on_readiness", f"rdy:month:sound:{month}.0", source)
            self.context.bot.send_document.side_effect = upload_then_leave
            upload = asyncio.create_task(press("on_graph_png", f"gpng:sound:{month}", graph))
            deletion_allowed = False
            cleanup_events = []

            async def delete_late(*, chat_id, message_id):
                if message_id == 2099 and not deletion_allowed:
                    raise TelegramBadRequest(method=None, message="message can't be deleted")
                cleanup_events.append(("delete", message_id))

            async def upload_replacement(*args, **kwargs):
                cleanup_events.append(("upload", 2104))
                return SimpleNamespace(message_id=2104)

            with patch.object(self.context.bot, "delete_message", side_effect=delete_late):
                try:
                    await asyncio.wait_for(started.wait(), timeout=3)
                    uploads = self.context.bot.send_document.await_count
                    source = await asyncio.wait_for(
                        press("on_service_selected", "service:service_settings:sound", graph), timeout=3,
                    )
                    reopened = await asyncio.wait_for(
                        press("on_readiness", f"rdy:month:sound:{month}.0", source), timeout=3,
                    )
                    await asyncio.wait_for(press("on_graph_png", f"gpng:sound:{month}", reopened), timeout=3)
                    self.assertEqual(self.context.bot.send_document.await_count, uploads)
                finally:
                    finish.set()
                    await asyncio.wait_for(upload, timeout=3)
                source = await press("on_service_selected", "service:service_settings:sound", reopened)
                reopened = await press("on_readiness", f"rdy:month:sound:{month}.0", source)
                await press("on_graph_png", f"gpng:sound:{month}", reopened)
                self.assertEqual(self.context.bot.send_document.await_count, uploads)

                deletion_allowed = True
                self.context.bot.send_document.side_effect = upload_replacement
                await press("on_graph_png", f"gpng:sound:{month}", reopened)
                self.assertEqual(self.context.bot.send_document.await_count, uploads + 1)
                self.assertLess(cleanup_events.index(("delete", 2099)),
                                cleanup_events.index(("upload", 2104)))
                source = await press("on_service_selected", "service:service_settings:sound", reopened)
                self.context.bot.delete_message.assert_any_await(chat_id=actor, message_id=2104)

            graph = await press("on_readiness", f"rdy:month:sound:{month}.0", source)
            self.context.bot.send_document.side_effect = None
            self.context.bot.send_document.return_value = SimpleNamespace(message_id=2100)
            with patch.object(self.registry, "is_super_admin", side_effect=[
                True, True, sqlite3.OperationalError("database unavailable"),
            ]):
                await press("on_graph_png", f"gpng:sound:{month}", graph)
            self.context.bot.delete_message.assert_any_await(chat_id=actor, message_id=2100)
            self.context.bot.send_document.return_value = SimpleNamespace(message_id=2101)
            await press("on_graph_png", f"gpng:sound:{month}", graph)
            source = await press("on_schedule_publication", f"spub:settings:sound:{month}", graph)
            self.context.bot.delete_message.assert_any_await(chat_id=actor, message_id=2101)

            graph = await press("on_readiness", f"rdy:month:sound:{month}.0", source)
            self.context.bot.send_document.return_value = SimpleNamespace(message_id=2102)
            uploads = self.context.bot.send_document.await_count
            delete_attempts = iter((False, False, True))

            async def delete_with_retry(*, chat_id, message_id):
                if message_id == 2102 and not next(delete_attempts):
                    raise TelegramAPIError(method=None, message="try again later")

            with patch.object(self.context.bot, "delete_message", side_effect=delete_with_retry):
                with patch.object(self.registry, "is_super_admin", side_effect=[
                    True, True, sqlite3.OperationalError("database unavailable"),
                ]):
                    await press("on_graph_png", f"gpng:sound:{month}", graph)
                await press("on_graph_png", f"gpng:sound:{month}", graph)
                self.assertEqual(self.context.bot.send_document.await_count, uploads + 1)
                self.context.bot.send_document.return_value = SimpleNamespace(message_id=2103)
                await press("on_graph_png", f"gpng:sound:{month}", graph)
                self.assertEqual(self.context.bot.send_document.await_count, uploads + 2)
                source = await press("on_schedule_publication", f"spub:settings:sound:{month}", graph)
                self.context.bot.delete_message.assert_any_await(chat_id=actor, message_id=2103)

            # Telegram cannot delete a stale preview after the deletion window.
            files = inspect.getclosurevars(self.callback_handler("on_graph_png")).nonlocals["graph_png_files"]
            graph = await press("on_readiness", f"rdy:month:sound:{month}.0", source)
            now = 200_000
            expired_attachment = (2200, now - 49 * 60 * 60)
            files[actor] = expired_attachment
            uploads = self.context.bot.send_document.await_count
            refused = TelegramBadRequest(method=None, message="message can't be deleted")
            with (
                patch.object(self.context.bot, "delete_message", side_effect=refused),
                patch("bot.handlers.monotonic", return_value=now),
            ):
                failed_notice = await press(
                    "on_graph_png", f"gpng:sound:{month}", graph,
                    answer_errors=[RuntimeError("cannot show warning"), None],
                )
                self.assertIn("Не удалось открыть картинку", shown_screens[failed_notice])
                self.assertEqual(files[actor], expired_attachment)
                self.assertEqual(self.context.bot.send_document.await_count, uploads)
                notice = await press("on_graph_png", f"gpng:sound:{month}", graph)
            self.assertIn("удалите её вручную", shown_screens[notice])
            self.assertEqual(self.context.bot.send_document.await_count, uploads + 1)
            self.assertEqual(files[actor][0], 2103)

            source = await press("on_schedule_publication", f"spub:settings:sound:{month}", graph)
            policy = await press("on_schedule_publication", f"spub:policy:sound:{month}.update", source)
            cleanup_started = asyncio.Event()
            finish_cleanup = asyncio.Event()

            async def delay_cleanup(*args, **kwargs):
                cleanup_started.set()
                await finish_cleanup.wait()

            with patch("bot.handlers.clean_previous_message", side_effect=delay_cleanup):
                first = asyncio.create_task(press(
                    "on_schedule_publication", f"spub:policyset:sound:{month}.update.new", policy,
                ))
                second = None
                try:
                    await asyncio.wait_for(cleanup_started.wait(), timeout=3)
                    second = asyncio.create_task(press(
                        "on_schedule_publication", f"spub:policyset:sound:{month}.update.edit", policy,
                    ))
                    await asyncio.sleep(0)
                finally:
                    finish_cleanup.set()
                    first_id = await asyncio.wait_for(first, timeout=3)
                    if second is not None:
                        second_id = await asyncio.wait_for(second, timeout=3)
            self.assertIn(first_id, shown_screens)
            self.assertNotIn(second_id, shown_screens)
            self.assertEqual(self.registry.get_service("sound")["schedule_publication_update"], "new")

        with patch("bot.handlers.schedule_plan.month_png", return_value=b"preview"):
            asyncio.run(run())

    def test_guarded_dialog_rechecks_ownership_after_clearing_old_screen(self):
        async def run():
            actor_id = 67890
            state = inspect.getclosurevars(self.callback_handler("on_readiness")).nonlocals
            pending = {"menu_message_id": 41, "menu_chat_id": actor_id}
            state["pending_inputs"][actor_id] = pending

            async def replace_pending(*args, **kwargs):
                state["pending_inputs"][actor_id] = {"operation": "new_preview"}

            message = self.message(actor_id, "")
            with patch("bot.handlers.clean_previous_message_by_id", side_effect=replace_pending):
                await self.dialog_sender()(
                    message, "Устаревший предпросмотр",
                    _dialog_guard=lambda: state["pending_inputs"][actor_id] is pending,
                    _dialog_fallback="График изменился.",
                    _dialog_document=object(),
                )
            message.answer.assert_awaited_once_with("График изменился.", parse_mode=None)
            self.context.bot.send_document.assert_not_awaited()

        asyncio.run(run())

    def test_png_preview_failure_keeps_approval_without_delivery_to_either_chat(self):
        from bot.excel_parser import RosterMember
        from tests.test_max_api import mock_max

        self.registry.set_group_chat(67890, "sound", -20002, enabled=True)
        self.registry.set_service_task_enabled(67890, "sound", "сборка", False)
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Алексей", ("звук",)),
            RosterMember("Борис", ("звук",)),
        ]})
        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(67890, "sound"), -9001, "Команда",
        )

        async def press(data):
            message = self.message(67890, "")
            await self.callback_handler("on_readiness")(SimpleNamespace(
                data=data, from_user=SimpleNamespace(id=67890),
                message=message, answer=AsyncMock(),
            ))
            return message

        async def run():
            await client.deliver(self.registry, MagicMock())
            session.request.reset_mock()
            built = await press("rdy:pfree:sound:202611")
            approval = next(data for data in self.callback_data_list(built) if data.startswith("rdy:pok:"))
            self.registry.set_schedule_publication_format(67890, "sound", "png")
            ask = await press(approval)
            done = await press(next(data for data in self.callback_data_list(ask) if data.startswith("rdy:pokok:")))
            self.assertIn("Отправить в чат служения?", done.answer.await_args.args[0])
            self.assertIn("MAX · Команда — ещё не отправляли", done.answer.await_args.args[0])
            self.assertIsNone(self.registry.max_schedule_publication("sound", "2026-11"))
            with patch("bot.handlers.schedule_plan.plan_png", side_effect=OSError("test")):
                composer = await self._click(done, lambda b: "Подготовить отправку" in b.text, actor_id=67890)
                preview = await self._click(composer.message, lambda b: b.text == "👁 Предпросмотр", actor_id=67890)
            self.assertIn("Не удалось подготовить PNG", preview.message.answer.await_args.args[0])
            self.assertTrue(self.callback_data_list(preview.message))
            self.assertIsNotNone(self.registry.get_schedule_plan("sound", "2026-11")["approved"])
            self.assertIsNone(self.registry.max_schedule_publication("sound", "2026-11"))
            session.request.assert_not_called()

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 12, 9, tzinfo=ZoneInfo("UTC"))
            asyncio.run(run())

    def test_auto_plan_approval_is_independent_of_png_preview_and_send(self):
        from bot.excel_parser import RosterMember

        self.registry.set_group_chat(67890, "sound", -20002, enabled=True)
        self.registry.set_readiness_settings(
            67890, "sound",
            plan_title_template="График на {month} утверждён\nУведомления настроены.",
        )
        self.registry.set_service_task_enabled(67890, "sound", "сборка", False)
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Алексей", ("звук",)),
            RosterMember("Борис", ("звук",)),
        ]})
        self.context.bot.send_document.return_value = SimpleNamespace(message_id=55)
        self.context.bot.pin_chat_message = AsyncMock()

        async def press(data, response_ids=(), source_id=None):
            callback = SimpleNamespace(
                data=data, from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""), answer=AsyncMock(),
            )
            if source_id is not None:
                callback.message.message_id = source_id
            if response_ids:
                callback.message.answer.side_effect = [
                    SimpleNamespace(message_id=message_id) for message_id in response_ids
                ]
            await self.callback_handler("on_readiness")(callback)
            callback.message.callback_answer = callback.answer
            return callback.message

        async def run():
            built = self.callback_data_list(await press("rdy:pfree:sound:202611"))
            approval = next(data for data in built if data.startswith("rdy:pok:"))
            old_confirmation = approval.replace("rdy:pok:", "rdy:pokok:", 1)
            with patch("bot.handlers.schedule_plan.publish", new=AsyncMock()) as publish:
                stale = await press(old_confirmation)
                self.assertIn("откройте предпросмотр заново", stale.callback_answer.await_args.args[0])
                publish.assert_not_awaited()

            self.registry.set_schedule_publication_format(67890, "sound", "png")
            ask = await press(approval, response_ids=(8101,))
            self.assertIn("Отправка в чат — отдельным шагом", ask.answer.await_args.args[0])
            confirm = next(data for data in self.callback_data_list(ask) if data.startswith("rdy:pokok:"))
            stale = await press(confirm, source_id=8099)
            stale.answer.assert_not_awaited()
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2026-11")["approved"])
            with patch("bot.handlers.schedule_plan.publish", new=AsyncMock()) as publish:
                done = await press(confirm, response_ids=(8102,), source_id=8101)
                publish.assert_not_awaited()
            self.assertIn("Отправить в чат служения?", done.answer.await_args.args[0])
            self.assertIsNotNone(self.registry.get_schedule_plan("sound", "2026-11")["approved"])
            self.context.bot.pin_chat_message.assert_not_awaited()
            self.assertFalse(any(c.args[0] == -20002 for c in self.context.bot.send_message.await_args_list))
            composer = await self._click(done, lambda b: "Подготовить отправку" in b.text, actor_id=67890)
            preview = await self._click(composer.message, lambda b: b.text == "👁 Предпросмотр", actor_id=67890)
            private_chat, preview_file = self.context.bot.send_document.await_args.args
            state = inspect.getclosurevars(self.callback_handler("on_readiness")).nonlocals
            preview_state = state["pending_inputs"][67890]
            self.assertNotIn(preview_file.data, preview_state.values())
            self.assertEqual(len(preview_state["png_digest"]), 32)
            self.assertEqual(private_chat, 67890)
            self.assertIn("График будет отправлен картинкой", preview.message.answer.await_args.args[0])

            async def send_and_open_help(chat_id, image, **kwargs):
                help_screen = await press("rdy:graphhelp:sound:202611.0")
                self.assertIn("Справка", help_screen.answer.await_args.args[0])
                return SimpleNamespace(message_id=55)

            self.context.bot.send_photo = AsyncMock(side_effect=send_and_open_help)
            confirmed = await self._click(preview.message, lambda b: b.text == "📤 Отправить", actor_id=67890)
            confirmed.message.answer.assert_awaited_once_with(
                "✅ График отправлен в чат служения", parse_mode=None,
            )
            await self._click(preview.message, lambda b: b.text == "📤 Отправить", actor_id=67890)
            self.context.bot.send_photo.assert_awaited_once()
            photo = self.context.bot.send_photo.await_args
            self.assertEqual((photo.args[0], photo.args[1].data), (-20002, preview_file.data))
            self.assertEqual(
                photo.kwargs["caption"], "График на ноябрь 2026 утверждён\nУведомления настроены.",
            )
            self.assertTrue(all(
                call.args[0] == 67890 for call in self.context.bot.send_document.await_args_list
            ))
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["publication_format"], "png")
            self.assertEqual(plan["message_ids"], [55])

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 12, 9, tzinfo=ZoneInfo("UTC"))
            asyncio.run(run())

    def test_graph_switches_from_december_to_february_and_keeps_selected_month(self):
        actor = 67890
        slots = {"2027-02-07": {"Микшер": ["Участник"]}}
        self.registry.save_schedule_draft(
            "sound", "2027-02", run_id=None, dates=list(slots),
            tasks=[{"name": "Микшер", "needed": 1}], slots=slots, last_served={},
        )
        before = self.registry.get_schedule_plan("sound", "2027-02")
        self.context.load_upcoming_service_events = AsyncMock(side_effect=AssertionError("Excel"))

        async def run():
            screen_id = 100

            async def press(data):
                nonlocal screen_id
                message = self.message(actor, "")
                message.message_id = screen_id
                message.answer.return_value = SimpleNamespace(message_id=screen_id + 1)
                handler = "on_graph_png" if data.startswith("gpng:") else "on_readiness"
                callback = SimpleNamespace(
                    data=data, from_user=SimpleNamespace(id=actor), message=message, answer=AsyncMock(),
                )
                await self.callback_handler(handler)(callback)
                if message.answer.await_count:
                    screen_id += 1
                    reply = message.answer.await_args
                    rows = reply.kwargs["reply_markup"].inline_keyboard
                    return reply.args[0], {button.text: button.callback_data for row in rows for button in row}

            _, december = await press("rdy:month:sound")
            self.assertEqual(list(december)[:3], ["✓ Дек 2026", "Янв 2027 →", "Февр 2027 →"])
            text, january = await press(december["Янв 2027 →"])
            self.assertIn("январь 2027", text)
            self.assertEqual(list(january)[:3], ["← Дек 2026", "✓ Янв 2027", "Февр 2027 →"])
            text, january = await press(january["✏️ Изменить"])
            self.assertIn("нет графика для редактирования", text)
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2027-01"))
            text, february = await press(january["Февр 2027 →"])
            self.assertIn("февраль 2027", text)
            self.assertIn("Участник", text)
            self.assertEqual(list(february)[:3], ["← Дек 2026", "← Янв 2027", "✓ Февр 2027"])
            self.context.bot.send_document.return_value = SimpleNamespace(message_id=501)
            with patch("bot.handlers.schedule_plan.month_png", return_value=b"preview") as render:
                await press(february["🖼 картинка"])
                self.assertEqual(render.call_args.args[2], date(2027, 2, 1))
            text, summary = await press(february["📊 Сводка"])
            self.assertIn("февраль 2027", text)
            self.assertIn("Нагрузка", text)
            _, graph = await press(summary["⬅️ К графику"])
            self.assertIn("✓ Февр 2027", graph)
            _, editor = await press(graph["✏️ Изменить"])
            self.assertTrue(any(data.startswith("rdy:pdate:sound:202702.") for data in editor.values()))
            _, draft = await press(editor["⬅️ К графику"])
            _, graph = await press(draft["⬅️ К графику"])
            self.assertIn("✓ Февр 2027", graph)
            _, december = await press(graph["← Дек 2026"])
            self.assertIn("✓ Дек 2026", december)
            self.assertEqual(self.registry.get_schedule_plan("sound", "2027-02"), before)
            self.context.load_upcoming_service_events.assert_not_awaited()
            self.context.load_service_task_assignments.assert_not_awaited()

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 31, 23, tzinfo=self.context.timezone)
            asyncio.run(run())

    def test_auto_button_builds_current_month_without_poll_or_excel(self):
        from bot.excel_parser import RosterMember

        self.registry.sync_service_rosters({"sound": [
            RosterMember("Алексей", ("звук",)),
        ]})
        self.context.load_upcoming_service_events = AsyncMock(side_effect=AssertionError("Excel"))
        self.context.bot.send_poll = AsyncMock()
        month = datetime.now(ZoneInfo("UTC")).strftime("%Y%m")

        async def run():
            async def press(data):
                cb = SimpleNamespace(
                    data=data, from_user=SimpleNamespace(id=67890),
                    message=self.message(67890, ""), answer=AsyncMock(),
                )
                await self.callback_handler("on_readiness")(cb)
                return cb

            screen = await press("rdy:month:sound")
            rows = screen.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            row = next(row for row in rows if any(b.text == "🧮 Авто" for b in row))
            self.assertEqual([b.text for b in row], ["🗳 Опрос", "🧮 Авто", "📥 Yandex", "📝 Тексты"])
            auto = next(b.callback_data for b in row if b.text == "🧮 Авто")
            self.assertEqual(auto, f"rdy:pfree:sound:{month}")
            key = month[:4] + "-" + month[4:]
            self.assertIsNone(self.registry.get_schedule_plan("sound", key))
            built = await press(auto)
            self.assertIn("Без опроса", built.message.answer.await_args.args[0])
            def back_button(callback):
                return next(
                    button for row in callback.message.answer.await_args.kwargs[
                        "reply_markup"
                    ].inline_keyboard for button in row
                    if button.text.startswith("⬅️ К ")
                )

            back = back_button(built)
            self.assertEqual((back.text, back.callback_data), ("⬅️ К графику", f"rdy:month:sound:{month}.0"))
            returned = await press(back.callback_data)
            self.assertIn("ЗВУК › График", returned.message.answer.await_args.args[0])
            self.assertNotIn("График › Опрос", returned.message.answer.await_args.args[0])
            plan = self.registry.get_schedule_plan("sound", key)
            self.assertIsNone(plan["run_id"])
            self.assertIsNone(plan["approved"])
            self.assertIsNone(self.registry.get_readiness_run("sound", key))
            self.assertTrue(any(values.get("звук") for values in plan["slots"].values()))
            reopened = await press(auto)
            self.assertEqual(back_button(reopened).callback_data, f"rdy:month:sound:{month}.0")
            dates = await press(f"rdy:pedit:sound:{month}")
            self.assertEqual(back_button(dates).callback_data, f"rdy:plan:sound:{month}")
            edited_back = await press(back_button(dates).callback_data)
            self.assertEqual(back_button(edited_back).callback_data, f"rdy:month:sound:{month}.0")
            self.assertEqual(self.registry.get_schedule_plan("sound", key)["slots"], plan["slots"])
            self.context.load_upcoming_service_events.assert_not_awaited()
            self.context.bot.send_poll.assert_not_awaited()

        asyncio.run(run())

    def test_failed_auto_calculation_does_not_replace_newer_screen(self):
        async def run(failure, message_id):
            started = asyncio.Event()
            release = asyncio.Event()

            async def fail_draft(*args, **kwargs):
                started.set()
                await release.wait()
                raise failure

            def callback(data, message_id):
                message = self.message(67890, "")
                message.answer.return_value = SimpleNamespace(message_id=message_id)
                return SimpleNamespace(
                    data=data, from_user=SimpleNamespace(id=67890),
                    message=message, answer=AsyncMock(),
                )

            handler = self.callback_handler("on_readiness")
            await handler(callback("rdy:month:sound:202611.0", message_id))
            old = callback("rdy:pfree:sound:202611", message_id + 1)
            newer = callback("rdy:month:sound:202612.0", message_id + 2)
            with patch("bot.handlers.schedule_plan.build_draft", side_effect=fail_draft):
                pending = asyncio.create_task(handler(old))
                try:
                    await asyncio.wait_for(started.wait(), timeout=2)
                    await handler(newer)
                finally:
                    release.set()
                    await pending

            self.assertIn("декабрь 2026", newer.message.answer.await_args.args[0])
            old.message.answer.assert_not_awaited()

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 12, 9, tzinfo=ZoneInfo("UTC"))
            for index, failure in enumerate((ValueError("Проверка"), RuntimeError("Сбой"))):
                with self.subTest(failure=type(failure).__name__):
                    asyncio.run(run(failure, 7100 + index * 10))

    def test_manual_duty_outside_team_is_available_and_saved_in_draft(self):
        from bot.excel_parser import RosterMember

        self.registry.set_service_task_enabled(67890, "kitchen", "пироги", False)
        self.registry.add_service_task(67890, "kitchen", "Скатерти")
        self.registry.set_task_dependency(
            67890, "kitchen", "Скатерти", ["старший", "в смене"],
        )
        self.registry.sync_service_rosters({"kitchen": [
            RosterMember("А", ("старший",)), RosterMember("Б", ("в смене",)),
            RosterMember("В", ("Скатерти",)),
        ]})
        month = datetime.now(ZoneInfo("UTC")).strftime("%Y%m")
        key = month[:4] + "-" + month[4:]

        async def run():
            async def press(data):
                cb = SimpleNamespace(
                    data=data, from_user=SimpleNamespace(id=67890),
                    message=self.message(67890, ""), answer=AsyncMock(),
                )
                await self.callback_handler("on_readiness")(cb)
                return cb

            def button(cb, prefix):
                if prefix == "rdy:pbulkinit:":
                    quick = next(data for data in self.callback_data_list(cb.message)
                                 if data.startswith("rdy:pquick:") and data.endswith(".remove"))
                    return quick.replace("rdy:pquick:", prefix, 1).removesuffix(".remove")
                return next(data for data in self.callback_data_list(cb.message)
                            if data.startswith(prefix))

            await press(f"rdy:pfree:kitchen:{month}")
            plan = self.registry.get_schedule_plan("kitchen", key)
            self.assertTrue(all(not values.get("Скатерти")
                                for values in plan["slots"].values()))
            first_day = plan["dates"][0]
            assigned_task = next(
                task["name"] for task in plan["tasks"]
                if task["name"] != "Скатерти"
            )
            slots = {
                day_key: {
                    task_name: list(people)
                    for task_name, people in assignments.items()
                }
                for day_key, assignments in plan["slots"].items()
            }
            for people in slots[first_day].values():
                people[:] = [person for person in people if person != "А"]
            slots[first_day][assigned_task] = ["А"]
            self.registry.set_schedule_slots(
                67890, "kitchen", key, slots
            )
            dates = await press(f"rdy:pedit:kitchen:{month}")
            day = await press(button(dates, "rdy:pdate:"))
            day_override = await press(button(day, "rdy:ptask:"))
            self.assertFalse(any(
                item.startswith("rdy:pday:")
                for item in self.callback_data_list(day_override.message)
            ), (
                day_override.message.answer.await_args.args[0],
                self.callback_data_list(day_override.message),
            ))
            bulk = await press(button(day, "rdy:pbulkinit:"))
            self.assertIn(
                "🗓",
                bulk.message.answer.await_args.args[0].lower(),
            )
            input_handler = next(
                item.callback for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_service_parameter"
            )
            removal_selection = self.message(67890, "1")
            await input_handler(removal_selection)
            self.assertIn(
                "Выбраны номера: 1",
                removal_selection.answer.await_args.args[0],
            )
            removed = await press(button(SimpleNamespace(message=removal_selection), "rdy:pbulkdel:"))
            self.assertIn(
                "выберите задачу",
                removed.message.answer.await_args.args[0].lower(),
            )
            choose_task = next(
                b.callback_data
                for row in removed.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for b in row if "Скатерти" in b.text
            )
            candidates = await press(choose_task)
            self.assertIn(
                "Участники, которые не назначены на этот день",
                candidates.message.answer.await_args.args[0],
            )
            selection = self.message(67890, "1")
            await input_handler(selection)
            candidates = await press(button(SimpleNamespace(message=selection), "rdy:pbulkadd:"))
            stale_save = button(candidates, "rdy:pbulksave:")
            cancel_handler = self.message_handler("on_cancel_service_command")
            cancel_message = self.message(67890, "/cancel")
            service_lock = readiness.service_lock
            lock_entries = 0

            class CancelOnLock:
                async def __aenter__(self):
                    await cancel_handler(cancel_message)

                async def __aexit__(self, exc_type, exc, traceback):
                    return False

            def cancel_after_load(service_id):
                nonlocal lock_entries
                lock_entries += 1
                if lock_entries == 2:
                    return CancelOnLock()
                return service_lock(service_id)

            with patch.object(
                readiness, "service_lock", side_effect=cancel_after_load
            ), patch.object(
                self.registry, "set_schedule_slots",
                wraps=self.registry.set_schedule_slots,
            ) as save_slots:
                cancelled = await press(stale_save)
            self.assertTrue(cancelled.answer.await_count)
            self.assertTrue(cancel_message.answer.await_count)
            self.assertTrue(
                cancelled.message.answer.await_args_list,
                cancelled.answer.await_args_list,
            )
            self.assertIn(
                "отмен", cancelled.message.answer.await_args.args[0].lower()
            )
            save_slots.assert_not_called()
            plan = self.registry.get_schedule_plan("kitchen", key)
            self.assertEqual(plan["slots"][first_day]["Скатерти"], [])
            self.assertEqual(plan["slots"][first_day][assigned_task], ["А"])

            dates = await press(f"rdy:pedit:kitchen:{month}")
            day = await press(button(dates, "rdy:pdate:"))
            bulk = await press(button(day, "rdy:pbulkinit:"))
            stale_delete = button(bulk, "rdy:pbulkdel:")
            current = await press(button(bulk, "rdy:pbulkkeep:"))
            self.assertIn("выберите задачу", current.message.answer.await_args.args[0].lower())
            current = await press(stale_delete)
            self.assertIn(
                "уже изменился",
                current.message.answer.await_args.args[0].lower(),
            )
            task_button = next(
                b.callback_data
                for row in current.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for b in row if "Скатерти" in b.text
            )
            current = await press(task_button)
            self.assertIn("1. В", "".join(
                call.args[0] for call in current.message.answer.await_args_list
            ))
            selection = self.message(67890, "1")
            await input_handler(selection)
            add_callback = button(SimpleNamespace(message=selection), "rdy:pbulkadd:")
            save_callback = button(SimpleNamespace(message=selection), "rdy:pbulksave:")
            invoked = False

            async def add_during_cleanup(*args, **kwargs):
                nonlocal invoked
                if not invoked:
                    invoked = True
                    await press(add_callback)

            with patch(
                "bot.handlers.clean_previous_message",
                new=AsyncMock(side_effect=add_during_cleanup),
            ):
                current = await press(save_callback)
            self.assertTrue(invoked)
            self.assertIn(
                "черновик изменился после нажатия",
                current.message.answer.await_args.args[0].lower(),
            )
            task_list = await press(button(current, "rdy:pbulkback:"))
            removal = await press(button(task_list, "rdy:pbulkback:"))
            removal_text = removal.message.answer.await_args.args[0]
            person_number = next(
                line.split("•", 1)[1].split(".", 1)[0].strip()
                for line in removal_text.splitlines()
                if "•" in line and ". В" in line
            )
            selection = self.message(67890, person_number)
            await input_handler(selection)
            task_list = await press(button(SimpleNamespace(message=selection), "rdy:pbulkdel:"))
            task_button = next(
                b.callback_data
                for row in task_list.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for b in row if "Скатерти" in b.text
            )
            current = await press(task_button)
            selection = self.message(67890, "1")
            await input_handler(selection)
            add_callback = button(SimpleNamespace(message=selection), "rdy:pbulkadd:")
            save_callback = button(SimpleNamespace(message=selection), "rdy:pbulksave:")
            lock_entries = 0

            class AddWhileSaving:
                async def __aenter__(self):
                    nonlocal lock_entries
                    lock_entries += 1
                    if lock_entries == 2:
                        await press(add_callback)

                async def __aexit__(self, exc_type, exc, traceback):
                    return False

            with patch.object(
                readiness, "service_lock",
                side_effect=lambda service_id: AddWhileSaving(),
            ):
                current = await press(save_callback)
            self.assertIn(
                "черновик изменился после нажатия",
                current.message.answer.await_args.args[0].lower(),
            )
            plan = self.registry.get_schedule_plan("kitchen", key)
            self.assertEqual(plan["slots"][plan["dates"][0]]["Скатерти"], [])
            stale_callback = await press(stale_save)
            self.assertIn(
                "устарел",
                stale_callback.answer.await_args.args[0].lower(),
            )
            await press(button(current, "rdy:pbulksave:"))
            plan = self.registry.get_schedule_plan("kitchen", key)
            self.assertEqual(plan["slots"][plan["dates"][0]]["Скатерти"], ["В"])
            self.assertIsNone(plan["approved"])
            shown = await press(f"rdy:plan:kitchen:{month}")
            ask = await press(button(shown, "rdy:pok:"))
            warning = await press(button(ask, "rdy:pokok:"))
            self.assertIn("не входит в смену", "".join(
                call.args[0] for call in warning.message.answer.await_args_list
            ))
            self.assertIsNone(self.registry.get_schedule_plan("kitchen", key)["approved"])

        asyncio.run(run())

    def test_incomplete_plan_extra_confirmation_and_cancel(self):
        from bot import schedule_plan
        from bot.excel_parser import RosterMember
        from unittest.mock import patch

        self.registry.set_service_task_enabled(67890, "kitchen", "пироги", False)
        self.registry.add_service_task(67890, "kitchen", "Скатерти")
        self.registry.set_task_dependency(
            67890, "kitchen", "Скатерти", ["старший", "в смене"],
        )
        self.registry.sync_service_rosters({"kitchen": [
            RosterMember("А", ("старший",)), RosterMember("Б", ("в смене",)),
        ]})
        month = datetime.now(ZoneInfo("UTC")).strftime("%Y%m")

        async def run():
            async def press(data, *, send=None):
                cb = SimpleNamespace(
                    data=data, from_user=SimpleNamespace(id=67890),
                    message=self.message(67890, ""), answer=AsyncMock(),
                )
                if send is not None:
                    cb.message.answer.side_effect = send
                await self.callback_handler("on_readiness")(cb)
                return cb

            def button(cb, prefix):
                return next(data for data in self.callback_data_list(cb.message)
                            if data.startswith(prefix))

            built = await press(f"rdy:pfree:kitchen:{month}")
            async def preview_confirmation():
                ask = await press(button(built, "rdy:pok:"))
                return button(ask, "rdy:pokok:")

            with patch.object(schedule_plan, "publish", new=AsyncMock()) as publish:
                warning = await press(await preview_confirmation())
                self.assertIn("не назначен", "".join(
                    call.args[0] for call in warning.message.answer.await_args_list
                ))
                confirm = button(warning, "rdy:pokok:")
                self.assertIn("menu:start", self.callback_data_list(warning.message))
                publish.assert_not_awaited()
                await press(button(warning, "rdy:plan:"))
                await press(confirm)
                publish.assert_not_awaited()
                warning = await press(await preview_confirmation())
                current = self.registry.get_schedule_plan(
                    "kitchen", month[:4] + "-" + month[4:],
                )
                changed_warnings = self.registry.task_assignment_warnings(
                    "kitchen", current["slots"], complete=True, month=current["month"],
                ) + ["Дополнительное предупреждение"]
                async def fail_warning_and_first_recovery(text, **kwargs):
                    if "График требует внимания" in text or "Не удалось утвердить график" in text:
                        raise TelegramAPIError(method=None, message="temporary send failure")
                    return SimpleNamespace(message_id=88)

                with patch.object(self.registry, "task_assignment_warnings",
                                  return_value=changed_warnings):
                    recovered = await press(
                        button(warning, "rdy:pokok:"), send=fail_warning_and_first_recovery,
                    )
                self.assertIn("Не удалось выполнить действие", recovered.message.answer.await_args.args[0])
                self.assertIn("График", recovered.message.answer.await_args.args[0])
                publish.assert_not_awaited()
                warning = await press(await preview_confirmation())
                self.context.bot.send_document = AsyncMock()
                done = await press(button(warning, "rdy:pokok:"))
                publish.assert_not_awaited()
                self.assertIn("Настроить чат", str(done.message.answer.await_args.kwargs["reply_markup"]))
                saved = self.registry.get_schedule_plan("kitchen", current["month"])
                self.assertTrue(saved["approval_warnings"])
                self.assertIsNotNone(saved["approved"])

        asyncio.run(run())

    def test_excel_load_database_error_does_not_replace_a_newer_screen(self):
        async def run():
            actor_id = 67890
            handler = self.callback_handler("on_excel_schedule")
            state = inspect.getclosurevars(handler).nonlocals
            started, release = asyncio.Event(), asyncio.Event()
            newer = self.message(actor_id, "")

            async def answer(*args, **kwargs):
                started.set()
                await release.wait()
                return SimpleNamespace(message_id=922)

            newer.answer.side_effect = answer
            newer_task = None

            async def load(**kwargs):
                nonlocal newer_task
                # Новый экран уже занял блокировку, но ещё не завершил отправку.
                newer_task = asyncio.create_task(self.dialog_sender()(newer, "Новый экран"))
                await asyncio.wait_for(started.wait(), timeout=2)
                release.set()
                return []

            async def press():
                callback = SimpleNamespace(
                    data="xls:load:sound:202611", from_user=SimpleNamespace(id=actor_id),
                    message=self.message(actor_id, ""), answer=AsyncMock(),
                )
                callback.message.answer.return_value = SimpleNamespace(message_id=921)
                await handler(callback)
                return callback.message

            self.context.load_upcoming_service_events = AsyncMock(return_value=[])
            with patch.object(self.registry, "list_service_tasks", side_effect=sqlite3.OperationalError):
                current = await press()
                self.assertIn("Ошибка базы данных", current.answer.await_args.args[0])
                self.assertIn("service:service_excel:sound", self.callback_data_list(current))
                self.context.load_upcoming_service_events.side_effect = load
                stale = await press()
                await newer_task
            self.assertEqual(stale.answer.await_count, 1)
            self.assertIn("читаю лист", stale.answer.await_args.args[0])
            self.assertEqual(state["nav_state"][actor_id]["screen"], 922)
            self.assertNotIn(922, [call.kwargs.get("message_id")
                                   for call in self.context.bot.delete_message.await_args_list])

        asyncio.run(run())

    def test_excel_confirmation_database_error_does_not_replace_a_newer_screen(self):
        async def run():
            actor_id = 67890
            handler = self.callback_handler("on_excel_schedule")
            state = inspect.getclosurevars(handler).nonlocals
            self.context.load_upcoming_service_events = AsyncMock(return_value=[
                ServiceEvent("sound", date(2026, 11, 1), (ServiceAssignment("звук", "А"),)),
            ])

            async def press(data):
                callback = SimpleNamespace(
                    data=data, from_user=SimpleNamespace(id=actor_id),
                    message=self.message(actor_id, ""), answer=AsyncMock(),
                )
                await handler(callback)
                return callback.message

            for action in ("ok", "warnok"):
                with self.subTest(action=action):
                    loaded = await press("xls:load:sound:202611")
                    confirm = next(item for item in self.callback_data_list(loaded)
                                   if item.startswith("xls:ok:"))
                    if action == "warnok":
                        with patch.object(self.registry, "task_assignment_warnings", return_value=["⚠️"]):
                            warning = await press(confirm)
                        confirm = next(item for item in self.callback_data_list(warning)
                                       if item.startswith("xls:warnok:"))
                    started, release = asyncio.Event(), asyncio.Event()
                    newer = self.message(actor_id, "")

                    async def answer(*args, **kwargs):
                        started.set()
                        await release.wait()
                        return SimpleNamespace(message_id=925)

                    def fail(*args):
                        release.set()
                        raise sqlite3.OperationalError

                    newer.answer.side_effect = answer
                    task = asyncio.create_task(self.dialog_sender()(newer, "Новый экран"))
                    await asyncio.wait_for(started.wait(), timeout=2)
                    try:
                        with patch.object(self.registry, "get_schedule_plan", side_effect=fail) as read:
                            stale = await asyncio.wait_for(press(confirm), timeout=2)
                        read.assert_called_once_with("sound", "2026-11")
                    finally:
                        release.set()
                        await task
                    stale.answer.assert_not_awaited()
                    self.assertEqual(state["nav_state"][actor_id]["screen"], 925)
                    self.assertIsNone(self.registry.get_schedule_plan("sound", "2026-11"))

        asyncio.run(run())

    def test_excel_warning_confirmation_and_validation_error_keep_navigation(self):
        from bot.excel_parser import RosterMember

        self.registry.set_group_chat(67890, "kitchen", -20002, enabled=True)
        self.registry.set_service_task_enabled(67890, "kitchen", "пироги", False)
        self.registry.add_service_task(67890, "kitchen", "Скатерти")
        self.registry.set_task_dependency(
            67890, "kitchen", "Скатерти", ["старший", "в смене"],
        )
        self.registry.sync_service_rosters({"kitchen": [
            RosterMember("А", ("старший", "Скатерти")),
            RosterMember("Б", ("в смене",)),
        ]})
        self.context.load_upcoming_service_events = AsyncMock(return_value=[
            ServiceEvent("kitchen", date(2026, 11, 1), (
                ServiceAssignment("старший", "А"), ServiceAssignment("в смене", "Б"),
            )),
        ])

        async def run():
            async def press(data):
                cb = SimpleNamespace(
                    data=data, from_user=SimpleNamespace(id=67890),
                    message=self.message(67890, ""), answer=AsyncMock(),
                )
                await self.callback_handler("on_excel_schedule")(cb)
                return cb

            def button(cb, prefix):
                return next(data for data in self.callback_data_list(cb.message)
                            if data.startswith(prefix))

            loaded = await press("xls:load:kitchen:202611")
            warning = await press(button(loaded, "xls:ok:"))
            self.assertIsNone(self.registry.get_schedule_plan("kitchen", "2026-11"))
            confirm = button(warning, "xls:warnok:")
            self.assertIn("menu:start", self.callback_data_list(warning.message))
            await press(button(warning, "xls:no:"))
            await press(confirm)
            self.assertIsNone(self.registry.get_schedule_plan("kitchen", "2026-11"))
            loaded = await press("xls:load:kitchen:202611")
            warning = await press(button(loaded, "xls:ok:"))
            confirm = button(warning, "xls:warnok:")
            # A hard validation error cannot be bypassed by confirming warnings.
            with patch.object(self.registry, "import_excel_plan",
                              side_effect=ValueError("test validation")):
                error = await press(confirm)
            self.assertTrue(any(data.startswith("service:") for data in
                                self.callback_data_list(error.message)))
            self.assertIn("test validation", "".join(
                call.args[0] for call in error.message.answer.await_args_list
            ))
            with patch.object(self.registry, "import_excel_plan",
                              side_effect=sqlite3.OperationalError("test database")):
                error = await press(confirm)
            self.assertIn("menu:start", self.callback_data_list(error.message))
            self.assertIn("service:service_excel:kitchen",
                          self.callback_data_list(error.message))
            imported = await press(confirm)
            self.assertIn("spub:text:kitchen:202611", self.callback_data_list(imported.message))
            self.assertIn("spub:png:kitchen:202611", self.callback_data_list(imported.message))
            saved = self.registry.get_schedule_plan("kitchen", "2026-11")
            self.assertIsNotNone(saved["approved"])
            self.assertTrue(saved["approval_warnings"])

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 12, 9, tzinfo=ZoneInfo("UTC"))
            asyncio.run(run())

    def test_error_screen_preserves_back_and_home(self):
        from bot.navigation import back_callback

        async def run():
            screen = SimpleNamespace(
                data="service:service_setup:sound",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""), answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(screen)
            self.registry.add_service_admin(67890, "sound", 24680)
            denied = SimpleNamespace(
                data="menu:service_admins",
                from_user=SimpleNamespace(id=24680),
                message=self.message(24680, ""), answer=AsyncMock(),
            )
            # An error with no earlier screen still has both exits.
            await self.callback_handler("on_start_menu")(denied)
            rows = denied.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual([b.text for row in rows for b in row],
                             ["⬅️ Назад", "🏠 В начало"])
            screen.from_user.id = 24680
            screen.message = self.message(24680, "")
            await self.callback_handler("on_service_selected")(screen)
            previous_back = back_callback(
                screen.message.answer.await_args.kwargs["reply_markup"],
            )
            self.assertIsNotNone(previous_back)
            denied.message = self.message(24680, "")
            await self.callback_handler("on_start_menu")(denied)
            rows = denied.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual(
                [b.callback_data for row in rows for b in row],
                [previous_back, "menu:start"],
            )

        asyncio.run(run())

    def test_schedule_without_poll_and_telegram_user(self):
        from bot.excel_parser import RosterMember

        self.registry.set_group_chat(67890, "sound", -1005555, enabled=True)
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Алексей", ("звук",)),
            RosterMember("Борис", ("звук",)),
        ]})
        self.context.bot.send_message.return_value = SimpleNamespace(
            message_id=21
        )
        self.context.bot.send_document = AsyncMock()
        today = datetime.now(ZoneInfo("UTC")).date()
        year, month = (
            (today.year + 1, 1) if today.month == 12
            else (today.year, today.month + 1)
        )
        key, month_arg = f"{year:04d}-{month:02d}", f"{year:04d}{month:02d}"
        handler = self.callback_handler("on_readiness")

        async def press(data):
            callback = SimpleNamespace(
                data=data,
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await handler(callback)
            return callback

        def text_of(callback):
            return callback.message.answer.await_args.args[0]

        def data_of(callback, prefix):
            if prefix == "rdy:pbulkinit:":
                quick = data_of(callback, "rdy:pquick:")
                return quick.replace("rdy:pquick:", prefix, 1).removesuffix(".remove")
            return next(
                button.callback_data
                for row in callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith(prefix)
            )

        async def run():
            screen = await press("rdy:open:sound")
            self.assertIn("ЗВУК › График › Опрос", text_of(screen))
            skipped = await press(f"rdy:skip:sound:{month_arg}")
            self.assertIn("Составить без опроса", text_of(skipped))
            built = await press(data_of(skipped, "rdy:pfree:"))
            self.assertIn("🧮 Без опроса", text_of(built))
            plan = self.registry.get_schedule_plan("sound", key)
            self.assertIsNone(plan["run_id"])
            first_day = plan["dates"][0]
            self.assertEqual(len(plan["slots"][first_day]["звук"]), 1)
            again = await press("rdy:open:sound")
            self.assertIn("(без опроса)", text_of(again))

            dates = await press(f"rdy:pedit:sound:{month_arg}")
            day = await press(data_of(dates, "rdy:pdate:"))
            slot = await press(data_of(day, "rdy:pbulkinit:"))
            task_list = await press(data_of(slot, "rdy:pbulkkeep:"))
            task = await press(data_of(task_list, "rdy:pbulktask:"))
            ask_user = await press(data_of(task, "rdy:pnew:"))
            request = ask_user.message.answer.await_args.kwargs[
                "reply_markup"
            ].keyboard[0][0].request_users
            invalid = self.message(67890, "")
            invalid.text = None
            invalid.users_shared = SimpleNamespace(
                request_id=request.request_id,
                users=[SimpleNamespace(
                    user_id=776, first_name="", last_name="", username="",
                )],
            )
            cancel_message = self.message(67890, "/cancel")
            cancel_handler = self.message_handler("on_cancel_service_command")

            class CancelDuringRecovery:
                async def __aenter__(self):
                    await cancel_handler(cancel_message)

                async def __aexit__(self, exc_type, exc, traceback):
                    return False

            with patch.object(
                readiness, "service_lock",
                side_effect=lambda service_id: CancelDuringRecovery(),
            ):
                await self.message_handler("on_users_shared")(invalid)
            self.assertTrue(cancel_message.answer.await_count)
            self.assertFalse(invalid.answer.await_args_list)
            stale = await press(data_of(task, "rdy:pbulksave:"))
            self.assertIn("устарел", stale.answer.await_args.args[0].lower())

            dates = await press(f"rdy:pedit:sound:{month_arg}")
            day = await press(data_of(dates, "rdy:pdate:"))
            slot = await press(data_of(day, "rdy:pbulkinit:"))
            task_list = await press(data_of(slot, "rdy:pbulkkeep:"))
            task = await press(data_of(task_list, "rdy:pbulktask:"))
            ask_user = await press(data_of(task, "rdy:pnew:"))
            parameter_handler = self.message_handler("on_service_parameter")
            back = self.message(67890, CONTACT_BACK_TEXT)
            await parameter_handler(back)
            self.assertIn(
                "Участники, которые не назначены на этот день",
                back.answer.await_args.args[0],
            )
            self.assertTrue(any(
                button.callback_data.startswith("rdy:pbulksave:")
                for row in back.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
            ))
            back_pnew = next(
                button.callback_data
                for row in back.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith("rdy:pnew:")
            )
            ask_user = await press(back_pnew)
            markup = ask_user.message.answer.await_args.kwargs["reply_markup"]
            request = markup.keyboard[0][0].request_users
            shared = self.message(67890, "")
            shared.text = None
            shared.users_shared = SimpleNamespace(
                request_id=request.request_id,
                users=[SimpleNamespace(
                    user_id=777, first_name="Сергей", last_name="Новый",
                    username="sergey_new",
                )],
            )
            # Однофамилец в составе без Telegram — новому имя с @username.
            self.registry.sync_service_rosters({"sound": [
                RosterMember("Алексей", ("звук",)),
                RosterMember("Борис", ("звук",)),
                RosterMember("Сергей Новый", ("сборка",)),
            ]})
            await self.message_handler("on_users_shared")(shared)
            self.assertIn(
                "Добавлен(а): Сергей Новый (@sergey_new)",
                shared.answer.await_args_list[-1].args[0],
            )
            self.assertIsNone(self.registry.service_person("sound", 777))
            save = next(
                button.callback_data
                for row in shared.answer.await_args_list[-1].kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row if button.text == "✅ Сохранить"
            )
            await press(save)
            plan = self.registry.get_schedule_plan("sound", key)
            self.assertEqual(
                plan["slots"][first_day]["звук"],
                ["Алексей", "Сергей Новый (@sergey_new)"],
            )
            namesake = next(
                item for item in self.registry.list_service_members("sound")
                if item["name"] == "Сергей Новый"
            )
            self.assertIsNone(namesake["telegram_id"])
            sergey = next(
                person for person in self.registry.readiness_people("sound")
                if person["telegram_id"] == 777
            )
            self.assertEqual(sergey["tasks"], ["звук"])

            plan_screen = await press(f"rdy:plan:sound:{month_arg}")
            ask = await press(data_of(plan_screen, "rdy:pok:"))
            done = await press(data_of(ask, "rdy:pokok:"))
            self.assertIn("✅ График утверждён", text_of(done))

        asyncio.run(run())

    def test_own_day_from_schedule_section(self):
        from bot.excel_parser import RosterMember

        self.registry.sync_service_rosters({"sound": [
            RosterMember("Катя Степанова", ("звук",)),
        ]})
        handler = self.callback_handler("on_readiness")

        async def press(data):
            callback = SimpleNamespace(
                data=data,
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await handler(callback)
            return callback

        def find(callback, text):
            return next(
                button.callback_data
                for row in callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.text.startswith(text)
            )

        async def run():
            section = await press("rdy:open:sound")
            own = await press(find(section, "📅 Свой день"))
            self.assertIn("Дни служения для всех", own.message.answer.await_args.args[0])
            person = await press(find(own, "📅 Катя Степанова"))
            chosen = await press(find(person, "📅 чт (вс -3)"))
            self.assertIn(
                "✅ Катя Степанова: чт (вс -3)",
                chosen.message.answer.await_args.args[0],
            )
            katya = next(
                item for item in self.registry.list_service_members("sound")
                if item["name"] == "Катя Степанова"
            )
            self.assertEqual(katya["day_offset"], -3)
            stale = await press(find(person, "📅 пт (вс -2)"))
            self.assertIn("устарел", stale.answer.await_args.args[0])

        asyncio.run(run())

    def test_section_shows_missed_autostart(self):
        handler = self.callback_handler("on_readiness")
        year, month = 2026, 12
        from bot import readiness as readiness_module

        start, deadline = readiness_module.schedule(
            self.registry.get_readiness_settings("sound"), year, month,
            ZoneInfo("UTC"),
        )

        async def open_at(moment):
            callback = SimpleNamespace(
                data="rdy:open:sound",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            with patch("bot.handlers.datetime") as clock:
                clock.now.return_value = moment
                clock.combine = datetime.combine
                clock.fromisoformat = datetime.fromisoformat
                await handler(callback)
            return "\n".join(
                call.args[0]
                for call in callback.message.answer.await_args_list
            )

        async def run():
            unbound = await open_at(deadline + timedelta(hours=1))
            self.assertIn("❗ Служение выключено", unbound)
            self.registry.set_group_chat(67890, "sound", -1005555, enabled=True)
            before = await open_at(start - timedelta(days=2))
            self.assertIn("▶️ Запуск:", before)
            self.assertNotIn("сроки прошли", before)
            after = await open_at(deadline + timedelta(hours=1))
            self.assertIn("Автозапуск выключен", after)
            self.assertIn("❗ Сейчас нужно запустить опрос вручную", after)
            enabled_at = deadline + timedelta(hours=1)
            with patch(
                "bot.service_registry._utc_now",
                return_value=enabled_at.isoformat(),
            ):
                self.registry.set_readiness_settings(
                    67890, "sound", enabled=True
                )
            # Включён только что (после окна) — не «ожидался».
            late = await open_at(enabled_at)
            self.assertIn("Автозапуск включён после времени запуска", late)
            with closing(sqlite3.connect(self.registry.path)) as connection:
                connection.execute(
                    "UPDATE readiness_settings SET enabled_at = ?",
                    ((start - timedelta(days=5)).isoformat(),),
                )
                connection.commit()
            expected = await open_at(deadline + timedelta(hours=1))
            self.assertIn("сроки прошли, опрос не запускался", expected)
            self.registry.set_group_chat(67890, "sound", -1005555, enabled=False)
            disabled = await open_at(deadline + timedelta(hours=1))
            self.assertIn("❗ Служение выключено", disabled)
            self.registry.set_group_chat(67890, "sound", -1005555, enabled=True)
            # Попытка автозапуска была и не удалась.
            self.registry.claim_readiness_notice(
                "sound", f"{year:04d}-{month:02d}", "launch"
            )
            failed = await open_at(start + timedelta(hours=1))
            self.assertIn("не удался", failed)
            # График составлен без опроса — подсказки «запустить» нет.
            self.registry.save_schedule_draft(
                "sound", f"{year:04d}-{month:02d}", run_id=None, dates=[],
                tasks=[], slots={}, last_served={},
            )
            planned = await open_at(deadline + timedelta(hours=1))
            self.assertNotIn("❗", planned)
            self.assertNotIn("сроки прошли", planned)

        asyncio.run(run())

    def test_command_screen_replaces_previous_menu(self):
        handler = self.message_handler("on_services")

        async def run():
            first = self.message(67890, "/services")
            first.answer = AsyncMock(return_value=SimpleNamespace(message_id=677))
            second = self.message(67890, "/services")
            second.answer = AsyncMock(return_value=SimpleNamespace(message_id=678))
            first.message_id, second.message_id = 10, 11
            await handler(first)
            await handler(second)
            self.context.bot.delete_message.assert_any_await(
                chat_id=67890, message_id=677
            )
            # Запоздавшая более ранняя команда свой экран не показывает и
            # экран новой не трогает.
            late = self.message(67890, "/services")
            late.message_id = 9
            late.answer = AsyncMock(return_value=SimpleNamespace(message_id=679))
            await handler(late)
            late.answer.assert_not_awaited()
            self.assertNotIn(
                678,
                [call.kwargs.get("message_id")
                 for call in self.context.bot.delete_message.await_args_list],
            )

        asyncio.run(run())

    def dialog_sender(self):
        return inspect.getclosurevars(self.callback_handler("on_service_selected")).nonlocals[
            "_send_dialog"
        ]

    def test_reminder_dialog_disables_link_preview(self):
        async def run():
            message = self.message(67890, "")
            await self.dialog_sender()(
                message, "Напоминание\nhttps://example.com/reminder",
            )
            sent = message.answer.await_args
            self.assertTrue(sent.kwargs["link_preview_options"].is_disabled)
            self.assertIn("https://example.com/reminder", sent.args[0])

        asyncio.run(run())

    def test_multipart_screen_is_cleaned_by_commands_inline_and_home(self):
        async def run():
            sender = self.dialog_sender()
            next_id = 700

            async def answer(*args, **kwargs):
                nonlocal next_id
                next_id += 1
                return SimpleNamespace(message_id=next_id)

            message = self.message(67890, "")
            message.answer.side_effect = answer
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="⬅️ К служению",
                    callback_data="service:service_settings:sound",
                ),
            ]])
            # An unrelated notification is never registered as part of a dialog.
            self.context.bot.send_message.return_value = SimpleNamespace(message_id=450)
            await self.context.bot.send_message(67890, "Независимое уведомление")
            self.context.bot.send_message.return_value = SimpleNamespace(message_id=451)
            for transition in ("command", "inline", "home"):
                ids = []
                await sender(
                    message, "Длинный экран\n" + "строка\n" * 180,
                    reply_markup=markup, _dialog_sent_ids=ids,
                )
                self.assertGreater(len(ids), 1)
                self.context.bot.delete_message.reset_mock()
                if transition == "command":
                    command = self.message(67890, "/services")
                    command.message_id = 100
                    command.answer.side_effect = answer
                    await self.message_handler("on_services")(command)
                elif transition == "inline":
                    callback = SimpleNamespace(
                        data="service:service_settings:sound",
                        from_user=SimpleNamespace(id=67890),
                        message=SimpleNamespace(
                            **{**vars(message), "message_id": ids[-1]},
                        ),
                        answer=AsyncMock(),
                    )
                    await self.callback_handler("on_service_selected")(callback)
                else:
                    home = self.message(67890, NAV_HOME_TEXT)
                    home.delete = AsyncMock()
                    home.answer.side_effect = answer
                    await self.message_handler("on_nav_button")(home)
                deleted = {
                    call.kwargs.get("message_id")
                    for call in self.context.bot.delete_message.await_args_list
                }
                self.assertTrue(set(ids) <= deleted, (transition, ids, deleted))
                self.assertNotIn(450, deleted)
            self.assertEqual(
                sum(call.args == (67890, "Независимое уведомление")
                    for call in self.context.bot.send_message.await_args_list),
                1,
            )

        asyncio.run(run())

    def test_partial_screen_failure_removes_sent_parts_and_propagates_error(self):
        async def run():
            message = self.message(67890, "")
            message.answer.side_effect = [
                SimpleNamespace(message_id=811), RuntimeError("send failed"),
            ]
            with self.assertRaisesRegex(RuntimeError, "send failed"):
                await self.dialog_sender()(message, "строка\n" * 180)
            self.context.bot.delete_message.assert_any_await(
                chat_id=67890, message_id=811,
            )

        asyncio.run(run())

    def test_text_only_multipart_result_is_removed_by_next_dialog(self):
        async def run():
            sender = self.dialog_sender()
            message = self.message(67890, "")
            message.answer.side_effect = [
                SimpleNamespace(message_id=index) for index in range(1100, 1110)
            ]
            ids = []
            await sender(message, "строка\n" * 180, _dialog_sent_ids=ids)
            await sender(message, "Следующий экран")
            deleted = {
                call.kwargs.get("message_id")
                for call in self.context.bot.delete_message.await_args_list
            }
            self.assertTrue(set(ids) <= deleted)
            self.assertGreater(len(ids), 1)

        asyncio.run(run())

    def test_paged_dialog_keeps_back_and_help_on_every_page(self):
        async def run():
            message = self.message(67890, "")
            buttons = [
                InlineKeyboardButton(text=f"Действие {index}", callback_data=f"action:{index}")
                for index in range(8)
            ] + [
                InlineKeyboardButton(text="❓ Справка", callback_data="help"),
                InlineKeyboardButton(text="⬅️ К служению", callback_data="back"),
            ]
            await self.dialog_sender()(
                message, "Выберите действие",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[b] for b in buttons]),
            )
            for _ in range(4):
                rows = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
                self.assertEqual(
                    [button.callback_data for button in rows[-1]], ["back", "help"],
                )
                self.assertLessEqual(sum(map(len, rows)), 6)
                next_button = next(
                    (button for row in rows for button in row if "Далее" in button.text),
                    None,
                )
                if next_button is None:
                    break
                callback = SimpleNamespace(
                    data=next_button.callback_data,
                    from_user=SimpleNamespace(id=67890),
                    message=message, answer=AsyncMock(),
                )
                await self.callback_handler("on_dialog_page")(callback)

        asyncio.run(run())

    def test_concurrent_dialogs_do_not_interleave_parts_or_leave_old_screen(self):
        async def run():
            sender = self.dialog_sender()
            sequence = []
            next_id = 900

            async def answer(text, **kwargs):
                nonlocal next_id
                next_id += 1
                message_id = next_id
                sequence.append("A" if "AAAA" in text else "B")
                await asyncio.sleep(0)
                return SimpleNamespace(message_id=message_id)

            message = self.message(67890, "")
            message.answer.side_effect = answer
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🏠 В начало", callback_data="menu:start"),
            ]])
            first_ids, second_ids = [], []
            await asyncio.gather(
                sender(message, "AAAA\n" * 200, reply_markup=markup,
                       _dialog_sent_ids=first_ids),
                sender(message, "BBBB\n" * 200, reply_markup=markup,
                       _dialog_sent_ids=second_ids),
            )
            self.assertEqual(sequence, ["A"] * len(first_ids) + ["B"] * len(second_ids))
            deleted = {
                call.kwargs.get("message_id")
                for call in self.context.bot.delete_message.await_args_list
            }
            self.assertTrue(set(first_ids) <= deleted)
            self.assertTrue(set(second_ids).isdisjoint(deleted))

        asyncio.run(run())

    def test_readiness_plan_edit_and_approve(self):
        from bot.excel_parser import RosterMember

        self.registry.set_group_chat(67890, "sound", -1005555, enabled=True)
        self.registry.set_service_task_schedule_label(67890, "sound", "звук", True)
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Алексей", ("звук",)),
            RosterMember("Борис", ("звук",)),
        ]})
        self.registry.set_responsible_contact(
            67890, "sound", "звук", "Алексей", 501
        )
        self.registry.set_responsible_contact(
            67890, "sound", "звук", "Борис", 502
        )
        self.context.bot.send_message.return_value = SimpleNamespace(
            message_id=21
        )
        self.context.bot.send_document = AsyncMock()
        today = datetime.now(ZoneInfo("UTC")).date()
        year, month = (
            (today.year + 1, 1) if today.month == 12
            else (today.year, today.month + 1)
        )
        key, month_arg = f"{year:04d}-{month:02d}", f"{year:04d}{month:02d}"
        from bot.readiness import month_sundays

        dates = [day.isoformat() for day in month_sundays(year, month)]
        run = self.registry.create_readiness_run(
            "sound", key, status="open", dates=dates, poll_id="plan-poll",
        )
        self.registry.record_readiness_answer(
            "plan-poll", 501, "", "Алексей", dates[:1]
        )
        self.registry.record_readiness_answer(
            "plan-poll", 502, "", "Борис", dates[1:2]
        )
        self.registry.close_readiness_run(run["id"])
        handler = self.callback_handler("on_readiness")

        async def press(data):
            callback = SimpleNamespace(
                data=data,
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await handler(callback)
            return callback

        def text_of(callback):
            return callback.message.answer.await_args.args[0]

        def buttons(callback):
            return [
                button
                for row in callback.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
            ]

        def data_of(callback, prefix):
            if prefix == "rdy:pbulkinit:":
                quick = data_of(callback, "rdy:pquick:")
                return quick.replace("rdy:pquick:", prefix, 1).removesuffix(".remove")
            return next(
                button.callback_data for button in buttons(callback)
                if button.callback_data.startswith(prefix)
            )

        async def run_test():
            screen = await press("rdy:open:sound")
            self.assertIn(
                f"rdy:plan:sound:{month_arg}",
                [button.callback_data for button in buttons(screen)],
            )
            plan_screen = await press(f"rdy:plan:sound:{month_arg}")
            self.assertIn("📋 ЗВУК › График › Опрос", text_of(plan_screen))
            self.assertIn("📝 Черновик", text_of(plan_screen))
            self.assertTrue(any(
                button.text == "⬅️ К опросу" and button.callback_data == f"rdy:open:sound:{month_arg}"
                for button in buttons(plan_screen)
            ))
            plan = self.registry.get_schedule_plan("sound", key)
            self.assertEqual(plan["slots"][dates[0]]["звук"], ["Алексей"])

            dates_screen = await press(f"rdy:pedit:sound:{month_arg}")
            day = await press(data_of(dates_screen, "rdy:pdate:"))
            slot = await press(data_of(day, "rdy:ptask:"))
            self.assertIn('• <a href="tg://user?id=501">Алексей</a>', text_of(slot))
            self.assertFalse(any(
                button.callback_data.startswith("rdy:pday:")
                for button in buttons(slot)
            ))
            bulk = await press(data_of(day, "rdy:pbulkinit:"))
            self.assertIn("1. <a href=\"tg://user?id=501\">Алексей</a>", text_of(bulk))
            self.assertIn("🎚️ звук", text_of(bulk))
            keep = data_of(bulk, "rdy:pbulkkeep:")
            task_list = await press(keep)
            task = next(
                button.callback_data for button in buttons(task_list)
                if button.callback_data.startswith("rdy:pbulktask:")
                and "звук" in button.text
            )
            candidates = await press(task)
            self.assertIn("1. Борис", text_of(candidates))
            input_handler = next(
                item.callback for item in self.admin_router.message.handlers
                if item.callback.__name__ == "on_service_parameter"
            )
            number_message = self.message(67890, "1")
            await input_handler(number_message)
            add = next(
                button for button in buttons(SimpleNamespace(message=number_message))
                if button.text == "➕ Добавить выбранных"
            )
            added = await press(add.callback_data)
            self.assertIn("Назначенные участники не будут заменены", text_of(added))
            self.assertEqual(
                self.registry.get_schedule_plan("sound", key)["slots"][dates[0]]["звук"],
                ["Алексей"],
            )
            task_list = await press(data_of(added, "rdy:pbulkback:"))
            removal = await press(data_of(task_list, "rdy:pbulkback:"))
            self.assertIn("2. <a href=\"tg://user?id=502\">Борис</a>", text_of(removal))
            selection = self.message(67890, "2")
            await input_handler(selection)
            task_list = await press(data_of(SimpleNamespace(message=selection), "rdy:pbulkdel:"))
            candidates = await press(data_of(task_list, "rdy:pbulktask:"))
            self.assertIn("1. Борис", text_of(candidates))
            selection = self.message(67890, "1")
            await input_handler(selection)
            added = await press(data_of(SimpleNamespace(message=selection), "rdy:pbulkadd:"))
            save = next(
                button for button in buttons(added)
                if button.text == "✅ Сохранить"
            )
            saved = await press(save.callback_data)
            plan = self.registry.get_schedule_plan("sound", key)
            self.assertEqual(plan["slots"][dates[0]]["звук"], ["Алексей", "Борис"])
            self.assertEqual(plan["edited"], 1)
            stale = await press(data_of(slot, "rdy:pdate:"))
            self.assertIn("График изменился", text_of(stale))

            # Удаление выполняется отдельно, сразу для всех назначений дня.
            task_again = await press(data_of(saved, "rdy:pbulkinit:"))
            number_message = self.message(67890, "1, 2")
            await input_handler(number_message)
            delete = next(
                button for button in buttons(SimpleNamespace(message=number_message))
                if button.text == "🗑 Удалить выбранных"
            )
            after_delete = await press(delete.callback_data)
            candidates = await press(data_of(after_delete, "rdy:pbulktask:"))
            self.assertIn("Алексей", text_of(candidates))
            after_delete = await press(data_of(candidates, "rdy:pbulkback:"))
            save = next(
                button for button in buttons(after_delete)
                if button.text == "✅ Сохранить без добавления"
            )
            await press(save.callback_data)
            plan = self.registry.get_schedule_plan("sound", key)
            self.assertEqual(plan["slots"][dates[0]]["звук"], [])
            self.assertEqual(plan["days"], {})

            plan_screen = await press(f"rdy:plan:sound:{month_arg}")
            # Кнопка прежней версии графика не срабатывает.
            outdated = await press(data_of(slot, "rdy:pdate:"))
            self.assertIn("График изменился", text_of(outdated))
            confirm = await press(data_of(plan_screen, "rdy:precalc:"))
            self.assertIn("Ручные правки сбросятся", text_of(confirm))
            await press(data_of(confirm, "rdy:precalcok:"))
            plan = self.registry.get_schedule_plan("sound", key)
            self.assertEqual(plan["edited"], 0)
            self.assertEqual(plan["slots"][dates[0]]["звук"], ["Алексей"])

            plan_screen = await press(f"rdy:plan:sound:{month_arg}")
            ask = await press(data_of(plan_screen, "rdy:pok:"))
            self.assertIn("Утвердить график", text_of(ask))
            self.context.bot.send_message.reset_mock()
            done = await press(data_of(ask, "rdy:pokok:"))
            self.assertIn("✅ График утверждён", text_of(done))
            chats = [
                call.args[0]
                for call in self.context.bot.send_message.await_args_list
            ]
            self.assertNotIn(-1005555, chats)
            self.assertNotIn(67890, chats)
            self.context.bot.send_document.assert_not_awaited()
            plan = self.registry.get_schedule_plan("sound", key)
            self.assertFalse(plan["dirty"])
            again = await press(data_of(ask, "rdy:pokok:"))
            self.assertIn("откройте предпросмотр заново", again.answer.await_args.args[0])
            again.message.answer.assert_not_awaited()
            old = await press("rdy:plan:sound:200001")
            self.assertIn("Экран устарел", text_of(old))

        asyncio.run(run_test())

    def test_approval_compares_namesakes_by_account_before_formatting(self):
        from bot import schedule_editor

        actor, month, day = 67890, "2027-01", "2027-01-03"
        reg = self.registry
        reg.set_group_chat(actor, "sound", -1005555, enabled=True)
        reg.bind_service_member(actor, "sound", "Анна", 5005, tasks=["сборка"])
        reg.save_schedule_draft(
            "sound", month, run_id=None, dates=[day], tasks=schedule_plan.plan_tasks(reg, "sound"),
            slots={day: {"звук": ["Анна"]}}, last_served={},
        )
        draft = schedule_editor.execute(reg, actor, "sound", month, {"action": "load"})
        schedule_editor.execute(reg, actor, "sound", month, {
            "action": "approve", "version": draft["version"], "acknowledged_warnings": draft["warnings"],
        })
        with reg._connection() as db:
            reg._write_contact(db, actor, "sound", "звук", "Анна", 5007, "")

        async def preview(key):
            plan = reg.set_schedule_slots(actor, "sound", month, {day: {"звук": [key]}})
            clicked = SimpleNamespace(
                data=f"rdy:pok:sound:202701.{schedule_plan.revision(plan)}",
                from_user=SimpleNamespace(id=actor),
                message=self.message(actor, ""), answer=AsyncMock(),
            )
            await self.callback_handler("on_readiness")(clicked)
            return clicked.message.answer.await_args.args[0]

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 4, 12, tzinfo=ZoneInfo("UTC"))
            self.assertIn("Назначения не изменились", asyncio.run(preview("Анна")))
            self.assertIn("Назначения не изменились", asyncio.run(preview("Анна · 5005")))
            text = asyncio.run(preview("Анна · 5007"))
            self.assertNotIn("Назначения не изменились", text)
            self.assertIn("Анна (1) → Анна (2)", text)
            self.assertNotRegex(text, "5005|5007|former:|replacement:")
            reg.approve_schedule_plan(actor, "sound", month, {day: {"звук": ["Анна · 5007"]}},
                                      chat_id=None, message_id=None)
            self.assertIn("Анна (2) → Анна (1)", asyncio.run(preview("Анна · 5005")))

    def test_telegram_rechecks_web_assignment_after_a_namesake_joins(self):
        from bot import schedule_editor

        actor, month, day = 67890, "2027-01", "2027-01-03"
        reg = self.registry
        reg.set_group_chat(actor, "sound", -1005555, enabled=True)
        reg.add_service_task(actor, "sound", "Дежурный")
        reg.set_task_dependency(actor, "sound", "Дежурный", ["звук"], mode="required")
        reg.bind_service_member(actor, "sound", "Анна", 5005, tasks=["звук"])
        slots = {day: {"звук": ["Анна"], "Дежурный": ["Анна"]}}
        reg.save_schedule_draft(
            "sound", month, run_id=None, dates=[day], tasks=schedule_plan.plan_tasks(reg, "sound"),
            slots=slots, last_served={},
        )
        draft = schedule_editor.execute(reg, actor, "sound", month, {"action": "load"})
        approved = schedule_editor.execute(reg, actor, "sound", month, {
            "action": "approve", "version": draft["version"], "acknowledged_warnings": draft["warnings"],
        })
        schedule_editor.execute(reg, actor, "sound", month, {"action": "create", "version": approved["version"]})
        with reg._connection() as db:
            reg._write_contact(db, actor, "sound", "Дежурный", "Анна", 5007, "")

        async def confirm():
            plan = reg.get_schedule_plan("sound", month)
            clicked = SimpleNamespace(
                data=f"rdy:pok:sound:202701.{schedule_plan.revision(plan)}",
                from_user=SimpleNamespace(id=actor),
                message=self.message(actor, ""), answer=AsyncMock(),
            )
            await self.callback_handler("on_readiness")(clicked)
            self.assertIn("Назначения не изменились", clicked.message.answer.await_args.args[0])
            prompt = await self._click(clicked.message, lambda b: b.text == "✅ Утвердить", actor_id=actor)
            self.assertIn("нет допуска", prompt.message.answer.await_args.args[0])
            self.assertNotRegex(prompt.message.answer.await_args.args[0], "5005|5007")
            done = await self._click(prompt.message, lambda b: "с предупреждениями" in b.text, actor_id=actor)
            self.assertIn("График утверждён", done.message.answer.await_args.args[0])

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 4, 12, tzinfo=ZoneInfo("UTC"))
            asyncio.run(confirm())
        current = reg.get_schedule_plan("sound", month)
        for task in ("звук", "Дежурный"):
            self.assertEqual(current["approved"][day][task], ["Анна · 5005"])

    def test_approval_keeps_existing_picture_until_explicit_send(self):
        actor_id, chat_id = 67890, -1005555
        month, day = "2026-12", "2026-12-13"
        self.registry.set_group_chat(actor_id, "sound", chat_id, enabled=True)
        self.registry.set_service_task_enabled(actor_id, "sound", "сборка", False)
        self.registry.set_service_task_people_needed(actor_id, "sound", "звук", 1, 2)
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Алексей", ("звук",)),
            RosterMember("Борис", ("звук",)),
        ]})
        self.registry.set_responsible_contact(actor_id, "sound", "звук", "Борис", 502)
        plan = self.registry.import_excel_plan(
            actor_id, "sound", month, dates=[day],
            tasks=[{"name": "звук", "needed": 1, "max": 2}],
            slots={day: {"звук": ["Алексей"]}}, days={},
        )
        self.registry.save_schedule_publication(
            actor_id, "sound", plan, chat_id=chat_id, message_ids=[41],
            thread_id=None, target_thread_id=None, publication_format="png",
            baseline=schedule_plan.published_baseline(plan),
        )
        updated = self.registry.set_schedule_slots(
            actor_id, "sound", month, {day: {"звук": ["Алексей", "Борис"]}},
        )
        self.context.bot.edit_message_media = AsyncMock()
        self.context.bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=42))

        async def run():
            clicked = SimpleNamespace(
                data=f"rdy:pok:sound:202612.{schedule_plan.revision(updated)}",
                from_user=SimpleNamespace(id=actor_id),
                message=self.message(actor_id, ""), answer=AsyncMock(),
            )
            await self.callback_handler("on_readiness")(clicked)
            self.assertIn("добавлен — Борис", clicked.message.answer.await_args.args[0])
            done = await self._click(
                clicked.message, lambda button: button.text == "✅ Утвердить", actor_id=actor_id,
            )
            self.assertIn("предыдущая версия", done.message.answer.await_args.args[0])
            self.context.bot.edit_message_media.assert_not_awaited()
            self.context.bot.send_photo.assert_not_awaited()
            self.assertFalse(any(
                call.args[0] == chat_id for call in self.context.bot.send_message.await_args_list
            ))
            current = self.registry.get_schedule_plan("sound", month)
            self.assertEqual(current["message_ids"], [41])
            self.assertEqual(current["approved"], updated["slots"])
            self.assertFalse(current["draft_changed"])
            self.assertTrue(current["publication_stale"])
            self.registry.set_schedule_publication_format(actor_id, "sound", "png")
            composer = await self._click(
                done.message, lambda button: "Подготовить отправку" in button.text, actor_id=actor_id,
            )
            preview = await self._click(
                composer.message, lambda button: button.text == "👁 Предпросмотр", actor_id=actor_id,
            )
            self.assertIn("График будет отправлен картинкой", preview.message.answer.await_args.args[0])
            self.context.bot.edit_message_media.assert_not_awaited()
            await self._click(
                preview.message, lambda button: button.text == "🔄 Обновить в чате", actor_id=actor_id,
            )
            self.context.bot.edit_message_media.assert_awaited_once()

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 4, 12, tzinfo=ZoneInfo("UTC"))
            asyncio.run(run())

    def test_old_approval_actions_and_cancel_cannot_send(self):
        actor_id, chat_id = 67890, -1005555
        month, day = "2026-12", "2026-12-13"
        self.registry.set_group_chat(actor_id, "sound", chat_id, enabled=True)
        plan = self.registry.import_excel_plan(
            actor_id, "sound", month, dates=[day],
            tasks=[{"name": "звук", "needed": 1}],
            slots={day: {"звук": ["Алексей"]}}, days={},
        )
        self.registry.save_schedule_publication(
            actor_id, "sound", plan, chat_id=chat_id, message_ids=[41],
            thread_id=None, target_thread_id=None, publication_format="text",
            baseline=schedule_plan.published_baseline(plan),
        )
        updated = self.registry.set_schedule_slots(
            actor_id, "sound", month, {day: {"звук": ["Борис"]}},
        )

        async def run():
            clicked = SimpleNamespace(
                data=f"rdy:pok:sound:202612.{schedule_plan.revision(updated)}",
                from_user=SimpleNamespace(id=actor_id),
                message=self.message(actor_id, ""), answer=AsyncMock(),
            )
            await self.callback_handler("on_readiness")(clicked)
            old = SimpleNamespace(
                data=clicked.data.replace(":pok:", ":pformat:") + ".current",
                from_user=clicked.from_user, message=self.message(actor_id, ""), answer=AsyncMock(),
            )
            await self.callback_handler("on_readiness")(old)
            self.assertIn("устарел", old.answer.await_args.args[0])
            self.assertEqual(self.registry.get_schedule_plan("sound", month)["approved"], plan["approved"])
            done = await self._click(clicked.message, lambda b: b.text == "✅ Утвердить", actor_id=actor_id)
            returned = await self._click(done.message, lambda b: b.text == "Не отправлять", actor_id=actor_id)
            self.assertIn("декабрь 2026", returned.message.answer.await_args.args[0])
            current = self.registry.get_schedule_plan("sound", month)
            self.assertEqual(current["approved"], updated["slots"])
            self.assertEqual(current["message_ids"], [41])
            self.assertFalse(any(c.args[0] == chat_id for c in self.context.bot.send_message.await_args_list))

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 4, 12, tzinfo=ZoneInfo("UTC"))
            asyncio.run(run())

    def test_telegram_checks_web_draft_conflicts_and_warnings_before_approval(self):
        from bot import schedule_editor

        actor, month, day = 67890, "2027-01", "2027-01-03"
        self.registry.set_group_chat(actor, "sound", -20002, enabled=True)
        for name, user_id in (("А", 501), ("Б", 502)):
            self.registry.bind_service_member(actor, "sound", name, user_id, tasks=["звук", "сборка"])
        self.registry.save_schedule_draft(
            "sound", month, run_id=None, dates=[day], tasks=schedule_plan.plan_tasks(self.registry, "sound"),
            slots={day: {"звук": ["А"], "сборка": ["Бывший участник"]}}, last_served={},
        )

        def edit(*operations):
            data = schedule_editor.execute(self.registry, actor, "sound", month, {"action": "load"})
            return schedule_editor.execute(self.registry, actor, "sound", month, {
                "action": "save", "version": data["version"], "operations": list(operations),
            })

        async def open_approval():
            callback = SimpleNamespace(
                data="rdy:plan:sound:202701", from_user=SimpleNamespace(id=actor),
                message=self.message(actor, ""), answer=AsyncMock(),
            )
            await self.callback_handler("on_readiness")(callback)
            return await self._click(callback.message, lambda b: b.text == "✅ Утвердить", actor_id=actor)

        async def run():
            self.assertTrue(edit()["errors"])
            blocked = await open_approval()
            self.assertIn("Исправьте ошибки", blocked.message.answer.await_args.args[0])
            self.assertFalse(any(data.startswith("rdy:pokok:") for data in self.callback_data_list(blocked.message)))
            conflict = edit({"op": "replace", "day": day, "task": "сборка",
                             "person": "Бывший участник", "new_person": "А"})
            self.assertFalse(conflict["errors"])
            self.assertTrue(conflict["warnings"])
            checked = await open_approval()
            prompt = await self._click(checked.message, lambda b: b.text == "✅ Утвердить", actor_id=actor)
            self.assertIn("занят", prompt.message.answer.await_args.args[0])
            self.assertIsNone(self.registry.get_schedule_plan("sound", month)["approved"])
            warning = edit({"op": "remove", "day": day, "task": "сборка", "person": "А"})
            self.assertTrue(warning["warnings"])
            checked = await open_approval()
            prompt = await self._click(checked.message, lambda b: b.text == "✅ Утвердить", actor_id=actor)
            self.assertIn("не хватает ответственных", prompt.message.answer.await_args.args[0])
            self.assertIsNone(self.registry.get_schedule_plan("sound", month)["approved"])
            self.registry.set_readiness_settings(actor, "sound", plan_common_template="Служение {service_name}")
            stale = await self._click(prompt.message, lambda b: "с предупреждениями" in b.text, actor_id=actor)
            self.assertIn("заново", stale.message.answer.await_args.args[0])
            self.assertIsNone(self.registry.get_schedule_plan("sound", month)["approved"])
            checked = await open_approval()
            self.assertIn("Служение Звук", checked.message.answer.await_args.args[0])
            prompt = await self._click(checked.message, lambda b: b.text == "✅ Утвердить", actor_id=actor)
            approved = await self._click(prompt.message, lambda b: "с предупреждениями" in b.text, actor_id=actor)
            self.assertIn("Отправить в чат служения?", approved.message.answer.await_args.args[0])
            saved = self.registry.get_schedule_plan("sound", month)
            self.assertEqual(saved["approved"], warning["slots"])
            self.assertFalse(saved["editor_draft"])
            self.assertFalse(any(c.args[0] == -20002 for c in self.context.bot.send_message.await_args_list))

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 4, 12, tzinfo=ZoneInfo("UTC"))
            asyncio.run(run())

    def test_telegram_approval_of_web_exceptions_requires_confirmation_and_keeps_them_private(self):
        from bot import schedule_editor

        actor, sid, month = 67890, "kitchen", "2027-01"
        head, team, duty = "старший", "в смене", "Скатерти"
        r = self.registry
        r.set_group_chat(actor, sid, -20002, enabled=True)
        r.set_service_task_enabled(actor, sid, "пироги", False)
        r.add_service_task(actor, sid, duty)
        r.set_task_dependency(actor, sid, duty, [head, team], mode="required")
        r.bind_service_member(actor, sid, "Анна", 501, tasks=[head, team, duty])
        r.bind_service_member(actor, sid, "Борис", 502, tasks=[team])
        # A namesake in a different role adds a Telegram ID to each internal roster key.
        with r._connection() as db:
            r._write_contact(db, actor, sid, head, "Борис", 503, "")
        key = "Борис · 502"
        dates = schedule_plan.free_run(sid, 2027, 1)["dates"]
        slots = {day: {head: ["Анна"], team: [key], duty: ["Анна"]} for day in dates}
        slots[dates[-1]][duty] = []
        r.save_schedule_draft(sid, month, run_id=None, dates=dates, tasks=schedule_plan.plan_tasks(r, sid),
                              slots=slots, last_served={})
        load = schedule_editor.execute(r, actor, sid, month, {"action": "load"})
        edited = schedule_editor.execute(r, actor, sid, month, {
            "action": "save", "version": load["version"], "operations": [
                {"op": "replace", "day": dates[0], "task": team, "person": key, "new_person": "Анна"},
                {"op": "replace", "day": dates[0], "task": duty, "person": "Анна", "new_person": key},
            ],
        })
        self.assertFalse(edited["errors"])
        reasons = ("не входит в смену", "нет допуска", "разными людьми")

        async def run():
            callback = SimpleNamespace(
                data="rdy:plan:kitchen:202701", from_user=SimpleNamespace(id=actor),
                message=self.message(actor, ""), answer=AsyncMock(),
            )
            await self.callback_handler("on_readiness")(callback)
            checked = await self._click(callback.message, lambda b: b.text == "✅ Утвердить", actor_id=actor)
            prompt = await self._click(checked.message, lambda b: b.text == "✅ Утвердить", actor_id=actor)
            self.assertNotIn(key, prompt.message.answer.await_args.args[0])
            for reason in reasons:
                self.assertIn(reason, prompt.message.answer.await_args.args[0])
            self.assertIsNone(r.get_schedule_plan(sid, month)["approved"])
            await self._click(prompt.message, lambda b: "с предупреждениями" in b.text, actor_id=actor)

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 4, 12, tzinfo=ZoneInfo("UTC"))
            asyncio.run(run())
        saved = r.get_schedule_plan(sid, month)
        self.assertEqual(saved["approved"], edited["slots"])
        self.assertFalse(any(c.args[0] == -20002 for c in self.context.bot.send_message.await_args_list))
        self.assertEqual(saved["approval_warnings"], [f"{dates[-1]} · {duty}: ответственный не назначен."])
        preview = schedule_plan.approved_publication_preview(r, r.get_service(sid), saved)
        self.assertNotIn(key, preview)
        with r._connection() as db:
            row, = db.execute("SELECT * FROM configuration_audit WHERE action='schedule_editor_exceptions'")
        self.assertEqual((row["actor_id"], row["service_id"]), (actor, sid))
        audit = json.loads(row["details_json"])
        self.assertEqual(audit["month"], month)
        self.assertEqual(audit["version"], edited["version"])
        for reason in reasons:
            self.assertIn(reason, "\n".join(audit["warnings"]))
            self.assertNotIn(reason, preview)

    def test_editor_button_and_deep_link_keep_service_month_and_permissions(self):
        actor_id, chat_id = 24680, -20002
        self.context.report_url = "https://bot.example.org/reports/"
        self.registry.add_service_admin(67890, "sound", actor_id)
        self.registry.set_group_chat(67890, "sound", chat_id, enabled=True)
        run = self.registry.create_readiness_run("sound", "2027-01", status="open", dates=["2027-01-03"])
        self.registry.close_readiness_run(run["id"])
        self.registry.import_excel_plan(
            67890, "sound", "2027-01", dates=["2027-01-03"],
            tasks=[{"name": "звук", "needed": 1}],
            slots={"2027-01-03": {"звук": ["Анна"]}}, days={},
        )

        async def run():
            for data in ("rdy:month:sound:202701.0", "rdy:plan:sound:202701", "rdy:pedit:sound:202701"):
                cb = SimpleNamespace(
                    data=data, from_user=SimpleNamespace(id=actor_id),
                    message=self.message(actor_id, ""), answer=AsyncMock(),
                )
                await self.callback_handler("on_readiness")(cb)
                rows = cb.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
                editor, *others = [button for row in rows for button in row if button.web_app]
                if data.startswith("rdy:month:"):
                    self.assertEqual([b.text for b in rows[0]], ["← Дек 2026", "✓ Янв 2027", "Февр 2027 →"])
                    self.assertEqual(rows[1], [editor])
                    self.assertEqual(editor.text, "🌐 Редактирование графика")
                    self.assertEqual(others[0].web_app.url, editor.web_app.url + "&panel=settings")
                else:
                    self.assertEqual(editor.text, "🌐 Открыть редактор графика")
                self.assertEqual(editor.web_app.url, self.context.report_url + "editor?service=sound&month=2027-01")
            self.assertEqual(self.registry.get_schedule_plan("sound", "2027-01")["source"], "excel")
            start = self.message_handler("on_start")
            group = self.message(actor_id, "/start send_202701_sound", chat_type="group")
            await start(group)
            group.answer.assert_not_awaited()
            other = self.message(actor_id, "/start send_202701_kitchen")
            await start(other)
            self.assertIn("Недостаточно прав", other.answer.await_args.args[0])
            old = self.message(actor_id, "/start send_2026123_sound")
            await start(old)
            self.assertIn("устарела", old.answer.await_args.args[0])
            outside = self.message(actor_id, "/start send_202703_sound")
            await start(outside)
            self.assertIn("устарела", outside.answer.await_args.args[0])
            self.registry.import_excel_plan(
                67890, "sound", "2027-02", dates=["2027-02-07"],
                tasks=[{"name": "звук", "needed": 1}],
                slots={"2027-02-07": {"звук": ["Анна"]}}, days={},
            )
            self.context.load_upcoming_service_events = AsyncMock(return_value=[
                ServiceEvent("sound", date(2027, month, day), (ServiceAssignment("звук", "Анна"),))
                for month, day in ((1, 31), (2, 7), (3, 7))
            ])
            entry = self.message(actor_id, "/start repl_202702_sound")
            await start(entry)
            labels = [b.text for row in entry.answer.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
            self.assertTrue(any("07.02" in label for label in labels), labels)
            self.assertFalse(any("31.01" in label or "07.03" in label for label in labels))
            self.registry.import_excel_plan(
                67890, "sound", "2027-01", dates=["2027-01-31"],
                tasks=[{"name": "звук", "needed": 1}],
                slots={"2027-01-31": {"звук": ["Анна"]}}, days={"2027-01-31": {"Анна": 1}},
            )
            self.context.load_upcoming_service_events.return_value = [
                ServiceEvent("sound", date(2027, 2, 1), (ServiceAssignment("звук", "Анна"),)),
            ]
            for month, expected in (("202701", True), ("202702", False)):
                entry = self.message(actor_id, f"/start repl_{month}_sound")
                await start(entry)
                rows = entry.answer.await_args.kwargs["reply_markup"].inline_keyboard
                self.assertEqual(any("01.02" in b.text for row in rows for b in row), expected)
            self.registry.import_excel_plan(
                67890, "sound", "2027-02", dates=["2027-02-07"],
                tasks=[{"name": "звук", "needed": 1}],
                slots={"2027-02-07": {"звук": ["Анна"]}}, days={"2027-02-07": {"Анна": -6}},
            )
            for month in ("202701", "202702"):
                entry = self.message(actor_id, f"/start repl_{month}_sound")
                await start(entry)
                rows = entry.answer.await_args.kwargs["reply_markup"].inline_keyboard
                self.assertEqual(sum("01.02" in b.text for row in rows for b in row), 1)
            for action, title in (("texts", "Тексты опроса"), ("view", "Вид отправки")):
                entry = self.message(actor_id, f"/start {action}_202702_sound")
                await start(entry)
                self.assertIn(title, entry.answer.await_args.args[0])
                self.assertIn("rdy:month:sound:202702.0", self.callback_data_list(entry))
            future = self.message(actor_id, "/start send_202702_sound")
            await start(future)
            graph = await self._click(future, lambda b: b.text == "⬅️ К графику", actor_id=actor_id)
            self.assertIn("февраль 2027", graph.message.answer.await_args.args[0])
            message = self.message(actor_id, "/start send_202701_sound")
            await start(message)
            self.assertNotIn("Анна", message.answer.await_args.args[0])
            self.assertIn("январь 2027", message.answer.await_args.args[0])
            self.assertIn("Свой текст — не добавлен", message.answer.await_args.args[0])
            preview = await self._click(message, lambda b: b.text == "👁 Предпросмотр", actor_id=actor_id)
            self.assertIn("Анна", preview.message.answer.await_args.args[0])
            self.assertIn("rdy:month:sound:202701.0", self.callback_data_list(message))
            self.registry.remove_service_admin(67890, "sound", actor_id)
            denied = await self._click(preview.message, lambda b: b.text == "📤 Отправить", actor_id=actor_id)
            self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])
            self.assertFalse(any(c.args[0] == chat_id for c in self.context.bot.send_message.await_args_list))

        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 4, 12, tzinfo=ZoneInfo("UTC"))
            asyncio.run(run())

    def test_service_admin_opens_own_service_tasks_only(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)
            callback = SimpleNamespace(
                data="svc_tasks:open:sound",
                from_user=SimpleNamespace(id=24680),
                message=self.message(24680, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_tasks")(callback)
            self.assertIn(
                "задачи", callback.message.answer.await_args.args[0]
            )
            other = SimpleNamespace(
                data="svc_tasks:open:kitchen",
                from_user=SimpleNamespace(id=24680),
                message=self.message(24680, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_tasks")(other)
            self.assertIn("Недостаточно прав", other.answer.await_args.args[0])
            other.message.answer.assert_not_awaited()

        asyncio.run(run())

    def test_service_card_for_service_admin_shows_own_sections(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)
            callback = SimpleNamespace(
                data="service:service_settings:sound",
                from_user=SimpleNamespace(id=24680),
                message=self.message(24680, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(callback)

            # Всё по служению, кроме назначения и снятия админов.
            self.assertEqual(
                self.callback_data_list(callback.message),
                ["service:service_contact:sound",
                 "rdy:month:sound", "svc_tasks:open:sound",
                 "service:service_reminders:sound", "service:service_setup:sound",
                 "service:service_help:sound"],
            )
            # В «⚙️ Настройки» — только групповой чат, без админов.
            setup = SimpleNamespace(
                data="service:service_setup:sound",
                from_user=SimpleNamespace(id=24680),
                message=self.message(24680, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(setup)
            self.assertEqual(
                self.callback_data_list(setup.message),
                ["service:service_chat:sound", "service:service_settings:sound"],
            )
            self.assertIn(
                "👤 Администраторы · 1",
                setup.message.answer.await_args.args[0],
            )

        asyncio.run(run())

    def test_service_admin_manages_own_service_but_not_admins(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)

            async def press(data):
                callback = SimpleNamespace(
                    data=data,
                    from_user=SimpleNamespace(id=24680),
                    message=self.message(24680, ""),
                    answer=AsyncMock(),
                )
                await self.callback_handler("on_service_selected")(callback)
                return callback

            chat = await press("service:service_chat:sound")
            self.assertIn(
                "› Групповой чат", chat.message.answer.await_args.args[0]
            )
            contact = await press("service:service_contact:sound")
            self.assertTrue(contact.message.answer.await_args_list)
            self.assertNotIn(
                "Недостаточно", str(contact.message.answer.await_args_list)
            )
            admins = await press("service:service_admin_add:sound")
            self.assertIn(
                "только супер-администратор",
                admins.message.answer.await_args.args[0],
            )

        asyncio.run(run())

    def test_service_card_reminder_shortcut_selects_general_or_task(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 12345)

            def callback(data):
                return SimpleNamespace(
                    data=data,
                    from_user=SimpleNamespace(id=12345),
                    message=self.message(12345, ""),
                    answer=AsyncMock(),
                )

            choices = callback("service:service_reminders:sound")
            await self.callback_handler("on_service_selected")(choices)
            self.assertIn(
                "🔔 Общие",
                [button.text for row in choices.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard for button in row],
            )
            general = await self._click(
                choices.message, lambda button: button.text == "🔔 Общие"
            )
            self.assertIn(
                "Всё служение",
                general.message.answer.await_args.args[0],
            )

            choices = callback("service:service_reminders:sound")
            await self.callback_handler("on_service_selected")(choices)
            disabled = await self._click(
                choices.message,
                lambda button: button.text.startswith("🔴"),
            )
            self.assertIn(
                "Сначала включите задачу",
                disabled.answer.await_args.args[0],
            )
            disabled.message.answer.assert_not_awaited()

            choices = callback("service:service_reminders:sound")
            await self.callback_handler("on_service_selected")(choices)
            task = await self._click(
                choices.message,
                lambda button: button.text.endswith("🎚️ звук"),
            )
            self.assertIn(
                "звук",
                task.message.answer.await_args.args[0],
            )

        asyncio.run(run())

    def test_service_reminder_summary_includes_disabled_recipients_and_no_approval(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)
            self.registry.set_group_chat(
                67890, "sound", -10055, enabled=True
            )
            self.registry.set_responsible_contact(
                67890, "sound", "Микшер", "Алексей", 24680
            )
            self.registry.set_user_notifications_enabled(
                24680, "sound", True
            )
            text_id = self.registry.ensure_user_text(
                24680, "sound", "Микшер"
            )
            self.registry.add_schedule(text_id, 2, "18:30")
            self.registry.set_responsible_contact(
                67890, "sound", "Свет", "Мария", 35791
            )
            inactive_text_id = self.registry.ensure_user_text(
                35791, "sound", "Свет"
            )
            self.registry.add_schedule(inactive_text_id, 1, "09:00")

            choices = SimpleNamespace(
                data="service:service_reminders:sound",
                from_user=SimpleNamespace(id=24680),
                message=self.message(24680, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(choices)
            summary_button = next(
                button
                for row in choices.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.text == "📊 Сводка"
            )
            summary = SimpleNamespace(
                data=summary_button.callback_data,
                from_user=SimpleNamespace(id=24680),
                message=self.message(24680, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(summary)

            text = summary.message.answer.await_args.args[0]
            self.assertIn("Алексей", text)
            self.assertIn("Микшер", text)
            self.assertIn("за 2 дня в 18:30", text)
            self.assertIn("не утверждён", text)
            self.assertIn("Мария", text)
            self.assertIn("часовой пояс: UTC", text)
            self.assertIn("Прогноз на", text)
            self.assertNotIn("24680", text)

        asyncio.run(run())

    def test_service_reminder_shortcut_uses_task_picker_for_large_list(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 12345)
            for name in ("Перевозка", "Сцена", "Свет", "Запись", "Фото", "Видео"):
                self.registry.add_service_task(67890, "sound", name)
            choices = SimpleNamespace(
                data="service:service_reminders:sound",
                from_user=SimpleNamespace(id=12345),
                message=self.message(12345, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(choices)
            self.assertIn(
                "📋 Выбрать задачу",
                [button.text for row in choices.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard for button in row],
            )
            picker = await self._click(
                choices.message,
                lambda button: button.text == "📋 Выбрать задачу",
            )
            picker_text = picker.message.answer.await_args.args[0]
            self.assertIn("выберите задачу", picker_text)
            self.assertIn("Страница 1/", picker_text)
            task = await self._click(
                picker.message, lambda button: button.text.endswith("🎚️ звук")
            )
            self.assertIn("звук", task.message.answer.await_args.args[0])

        asyncio.run(run())

    def test_summary_month_refresh_paging_stale_buttons_and_revoked_access(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)
            for index in range(70):
                person = 30000 + index
                self.registry.set_responsible_contact(
                    67890, "sound", "Микшер", f"Участник {index:02}", person,
                )
                text_id = self.registry.ensure_user_text(person, "sound", "Микшер")
                self.registry.add_schedule(text_id, 1, "18:00")
            opening = SimpleNamespace(
                data="service:service_reminder_summary:sound",
                from_user=SimpleNamespace(id=24680),
                message=self.message(24680, ""), answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(opening)
            shown_names = set()
            page_message = opening.message
            while True:
                page_text = page_message.answer.await_args.args[0]
                self.assertLessEqual(visible_units(page_text), 4000)
                shown_names.update(
                    f"Участник {index:02}" for index in range(70)
                    if f"Участник {index:02}" in page_text
                )
                page_markup = page_message.answer.await_args.kwargs["reply_markup"]
                if not any(
                    item.text == "➡️ Далее"
                    for row in page_markup.inline_keyboard for item in row
                ):
                    break
                moved = await self._click(
                    page_message, lambda item: item.text == "➡️ Далее",
                    actor_id=24680,
                )
                page_message = moved.message
            self.assertEqual(len(shown_names), 70)
            # Start a fresh screen before exercising token invalidation.
            opening = SimpleNamespace(
                data="service:service_reminder_summary:sound",
                from_user=SimpleNamespace(id=24680),
                message=self.message(24680, ""), answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(opening)
            original = opening.message.answer.await_args.kwargs["reply_markup"]
            original_next = next(
                item for row in original.inline_keyboard for item in row
                if item.text == "➡️ Далее"
            )
            second = await self._click(
                opening.message, lambda item: item.text == "➡️ Далее", actor_id=24680,
            )
            text = second.message.answer.await_args.args[0]
            self.assertIn("Страница 2/", text)
            stale = SimpleNamespace(
                data=original_next.callback_data,
                from_user=SimpleNamespace(id=24680),
                message=self.message(24680, ""), answer=AsyncMock(),
            )
            await self.callback_handler("on_personal_summary_page")(stale)
            self.assertIn("устарел", stale.answer.await_args.args[0])
            stale.message.answer.assert_not_awaited()
            following = await self._click(
                second.message, lambda item: item.text == "📅 Следующий месяц",
                actor_id=24680,
            )
            now = datetime.now(self.context.timezone)
            expected = date(*next_month(now.year, now.month), 1)
            self.assertIn(
                month_title(expected.year, expected.month),
                following.message.answer.await_args.args[0],
            )
            refreshed = await self._click(
                following.message, lambda item: item.text == "🔄 Обновить",
                actor_id=24680,
            )
            markup = refreshed.message.answer.await_args.kwargs["reply_markup"]
            self.assertLessEqual(sum(map(len, markup.inline_keyboard)), 6)
            self.registry.remove_service_admin(67890, "sound", 24680)
            denied = await self._click(
                refreshed.message, lambda item: item.text == "🔄 Обновить",
                actor_id=24680,
            )
            denied.message.answer.assert_not_awaited()
            self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])
            self.context.bot.send_message.assert_not_awaited()
            self.context.load_service_task_assignments.assert_not_awaited()

        asyncio.run(run())

    def test_summary_database_failure_is_an_error_with_retry(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)
            opening = SimpleNamespace(
                data="service:service_reminder_summary:sound",
                from_user=SimpleNamespace(id=24680),
                message=self.message(24680, ""), answer=AsyncMock(),
            )
            with patch.object(
                self.registry, "get_schedule_plan",
                side_effect=sqlite3.OperationalError("database unavailable"),
            ):
                await self.callback_handler("on_service_selected")(opening)
            text = opening.message.answer.await_args.args[0]
            self.assertIn("Прогноз недоступен", text)
            self.assertNotIn("Нет ответственных", text)
            self.context.debug_logger.exception.assert_called()
            retry = await self._click(
                opening.message, lambda item: item.text == "🔄 Обновить",
                actor_id=24680,
            )
            self.assertNotIn("Прогноз недоступен", retry.message.answer.await_args.args[0])

        asyncio.run(run())

    def test_service_reminder_shortcut_opens_general_list_without_tasks(self):
        async def run():
            self.registry.add_service_admin(67890, "books", 12345)
            self.registry.add_group_reminder(
                67890, "books", 1, "10:00", "Напоминание о книгах"
            )
            callback = SimpleNamespace(
                data="service:service_reminders:books",
                from_user=SimpleNamespace(id=12345),
                message=self.message(12345, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_selected")(callback)
            text = callback.message.answer.await_args.args[0]
            self.assertIn("нет отдельных задач", text)
            self.assertIn("1. ✅", text)
            self.assertIn("Напоминание о книгах", text)
            self.assertNotIn(
                "Общие",
                [
                    button.text
                    for row in callback.message.answer.await_args.kwargs[
                        "reply_markup"
                    ].inline_keyboard
                    for button in row
                ],
            )
            self.assertTrue(any(
                data.startswith("group_reminder:open:books:")
                for data in self.callback_data_list(callback.message)
            ))
            summary = await self._click(
                callback.message,
                lambda button: button.text == "📊 Сводка личных",
                actor_id=12345,
            )
            summary_text = summary.message.answer.await_args.args[0]
            self.assertIn("Нет ответственных", summary_text)
            back = await self._click(
                summary.message,
                lambda button: button.text == "⬅️ К напоминаниям",
                actor_id=12345,
            )
            self.assertIn(
                "Напоминание о книгах",
                back.message.answer.await_args.args[0],
            )

        asyncio.run(run())

    def test_manual_chat_id_requires_membership_for_service_admin(self):
        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)
            self.context.bot.get_chat = AsyncMock(
                return_value=SimpleNamespace(type="channel")
            )
            self.context.bot.get_chat_member = AsyncMock(
                return_value=SimpleNamespace(status="member")
            )
            self.context.bot.get_chat.side_effect = asyncio.TimeoutError()
            slow = self.message(24680, "/service_chat sound -100555 on")
            await self.message_handler("on_service_chat")(slow)
            self.assertIn("Не удалось проверить", slow.answer.await_args.args[0])
            self.context.bot.get_chat.side_effect = None
            channel = self.message(24680, "/service_chat sound -100555 on")
            await self.message_handler("on_service_chat")(channel)
            self.assertIn("не группа", channel.answer.await_args.args[0])
            self.context.bot.get_chat.return_value = SimpleNamespace(
                type="supergroup"
            )
            self.context.bot.get_chat_member.return_value = SimpleNamespace(
                status="left"
            )
            command = self.message(24680, "/service_chat sound -100555 on")
            await self.message_handler("on_service_chat")(command)
            self.assertIn("не состоите", command.answer.await_args.args[0])
            self.assertNotEqual(
                self.registry.get_service("sound")["group_chat_id"], -100555
            )
            self.context.bot.get_chat_member.return_value = SimpleNamespace(
                status="member"
            )
            command = self.message(24680, "/service_chat sound -100555 on")
            await self.message_handler("on_service_chat")(command)
            self.assertIn("<code>/here sound</code>", command.answer.await_args.args[0])
            self.assertEqual(
                self.registry.get_service("sound")["group_chat_id"], -100555
            )

        asyncio.run(run())

    def test_manual_chat_off_requires_confirmation_before_any_change(self):
        async def run():
            self.registry.set_group_chat(67890, "sound", -100444, enabled=True)
            self.context.bot.get_chat = AsyncMock(return_value=SimpleNamespace(
                type="supergroup", title="Чат", username=None, invite_link=None,
            ))
            self.context.bot.get_chat_member = AsyncMock(
                return_value=SimpleNamespace(status="member"),
            )
            before = self.registry.get_service("sound")
            for actor in (67890, 24680):
                if actor == 24680:
                    self.registry.add_service_admin(67890, "sound", actor)
                picker = SimpleNamespace(
                    data="service:service_chat_set:sound",
                    from_user=SimpleNamespace(id=actor),
                    message=self.message(actor, ""), answer=AsyncMock(),
                )
                await self.callback_handler("on_service_selected")(picker)
                typed = self.message(actor, "-100555 off")
                await self.message_handler("on_service_parameter")(typed)
                self.assertEqual(self.registry.get_service("sound"), before)
                if actor == 24680:
                    self.assertIn("суперадминистратор", typed.answer.await_args.args[0])
                    continue
                confirm = self.callback_data_list(typed)[0]
                self.assertTrue(confirm.startswith("disable:sound:"))
                await self.callback_handler("on_service_disable")(SimpleNamespace(
                    data=confirm, from_user=SimpleNamespace(id=actor),
                    message=typed, answer=AsyncMock(),
                ))
                service = self.registry.get_service("sound")
                self.assertFalse(service["enabled"])
                self.assertEqual(service["group_chat_id"], -100555)
                self.registry.set_group_chat(
                    67890, "sound", before["group_chat_id"], enabled=before["enabled"],
                )

        asyncio.run(run())

    def test_service_card_hub_buttons_open_sections(self):
        async def run():
            for operation, expected in (
                ("service_chat", "› Групповой чат"),
                ("service_admin_remove", "введите Telegram ID"),
            ):
                callback = SimpleNamespace(
                    data=f"service:{operation}:sound",
                    from_user=SimpleNamespace(id=67890),
                    message=self.message(67890, ""),
                    answer=AsyncMock(),
                )
                await self.callback_handler("on_service_selected")(callback)
                self.assertIn(
                    expected, callback.message.answer.await_args.args[0]
                )

        asyncio.run(run())

    def overview_events(self):
        return [
            ServiceEvent(
                "sound",
                date(2026, 10, 25),
                (
                    ServiceAssignment("Микшер", "Алексей"),
                    ServiceAssignment("Микшер", "Мария"),
                    ServiceAssignment("Пульт", "Иван"),
                    ServiceAssignment("Праздник", "", True),
                ),
            ),
            ServiceEvent(
                "books", date(2026, 10, 25), (ServiceAssignment("Слайды", "Ольга"),)
            ),
            ServiceEvent(
                "sound", date(2026, 11, 1), (ServiceAssignment("Микшер", "Олег"),)
            ),
        ]

    async def open_contact_overview(self):
        self.registry.set_responsible_contact(
            67890, "sound", "Микшер", "Алексей", 11111, "alex"
        )
        self.registry.set_responsible_contact(
            67890, "sound", "Пульт", "Иван", 33333
        )
        self.context.load_upcoming_service_events = AsyncMock(
            return_value=self.overview_events()
        )
        self.context.load_service_task_assignments = AsyncMock(
            return_value={"Микшер": ["Алексей", "Мария"], "Пульт": ["Иван"]}
        )
        message = self.message(67890, "/service_contact sound")
        await self.message_handler("on_service_contact")(message)
        # «👥 Ответственные» открывается списком людей; даты — кнопкой.
        self.assertIn("ЗВУК › 👥 Состав", message.answer.await_args.args[0])
        dates = await self.press_contact(message, "🗓 По датам графика")
        return dates.message

    async def press_contact(self, source, label):
        button = next(
            button
            for row in source.answer.await_args.kwargs["reply_markup"].inline_keyboard
            for button in row
            if button.text == label
        )
        callback = SimpleNamespace(
            data=button.callback_data,
            from_user=SimpleNamespace(id=67890),
            message=self.message(67890, ""),
            answer=AsyncMock(),
        )
        handler = (
            "on_contact_navigation"
            if button.callback_data.startswith("contact_nav:")
            else "on_service_selected"
        )
        await self.callback_handler(handler)(callback)
        return callback

    def test_contact_overview_shows_people_and_link_status_by_date(self):
        async def run():
            message = await self.open_contact_overview()

            text = message.answer.await_args.args[0]
            self.assertIn("👥 Ответственные · ЗВУК", text)
            self.assertIn("🗓 25.10.2026, вс · 1 из 2", text)
            self.assertIn("• Алексей — ✅ @alex", text)
            self.assertIn("• Мария — ⚪ не привязан", text)
            self.assertIn("• Иван — ✅ привязан", text)
            self.assertIn("ℹ️ Праздник", text)
            self.assertIn("📊 Привязано 2 из 3", text)
            self.assertNotIn("Ольга", text)
            self.assertNotIn("11111", text)
            self.assertNotIn("33333", text)
            rows = [
                [button.text for button in row]
                for row in message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
            ]
            self.assertEqual(
                rows,
                [
                    ["➡️ 01.11"],
                    ["👥 К списку ответственных"],
                    ["🔔 Напоминания"],
                    ["⬅️ К карточке служения"],
                ],
            )

        asyncio.run(run())

    def test_contact_overview_navigates_dates_and_rejects_stale_buttons(self):
        async def run():
            message = await self.open_contact_overview()
            following = await self.press_contact(message, "➡️ 01.11")

            text = following.message.answer.await_args.args[0]
            self.assertIn("🗓 01.11.2026, вс · 2 из 2", text)
            self.assertIn("• Олег — ⚪ не привязан", text)
            stale = await self.press_contact(message, "👥 К списку ответственных")
            self.assertIn("устарел", stale.answer.await_args.args[0])
            back = await self.press_contact(following.message, "⬅️ 25.10")
            self.assertIn("1 из 2", back.message.answer.await_args.args[0])

        asyncio.run(run())

    def test_contact_overview_edit_opens_tasks_and_returns(self):
        async def run():
            message = await self.open_contact_overview()
            tasks = await self.press_contact(message, "👥 К списку ответственных")

            self.assertIn(
                "ЗВУК › 👥 Состав", tasks.message.answer.await_args.args[0]
            )
            overview = await self.press_contact(
                tasks.message, "🗓 По датам графика"
            )
            self.assertIn(
                "📊 Привязано 2 из 3", overview.message.answer.await_args.args[0]
            )

        asyncio.run(run())

    def test_contact_overview_opens_notifications_and_card(self):
        async def run():
            message = await self.open_contact_overview()
            notify = await self.press_contact(message, "🔔 Напоминания")
            self.assertIn(
                "ЗВУК", notify.message.answer.await_args.args[0]
            )
            self.assertIsNotNone(
                notify.message.answer.await_args.kwargs.get("reply_markup")
            )

            message = await self.open_contact_overview()
            card = await self.press_contact(message, "⬅️ К карточке служения")
            self.assertIn(
                "📋 ЗВУК", card.message.answer.await_args.args[0]
            )

        asyncio.run(run())

    def test_contact_overview_reports_unavailable_dates(self):
        async def run():
            self.context.load_upcoming_service_events = AsyncMock(
                side_effect=RuntimeError("offline")
            )
            message = self.message(67890, "/service_contact sound")
            await self.message_handler("on_service_contact")(message)
            self.assertIn("ЗВУК › 👥 Состав", message.answer.await_args.args[0])
            dates = await self.press_contact(message, "🗓 По датам графика")
            self.assertIn(
                "Не удалось загрузить график по датам",
                dates.message.answer.await_args.args[0],
            )
            tasks = await self.press_contact(
                dates.message, "👥 К списку ответственных"
            )
            self.assertIn(
                "ЗВУК › 👥 Состав", tasks.message.answer.await_args.args[0]
            )

        asyncio.run(run())

    @staticmethod
    def inline_labels(message):
        return [
            button.text
            for row in message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard
            for button in row
        ]

    async def press_inline(self, source, label, handler):
        button = next(
            button
            for row in source.answer.await_args.kwargs["reply_markup"].inline_keyboard
            for button in row
            if button.text == label
        )
        callback = SimpleNamespace(
            data=button.callback_data,
            from_user=SimpleNamespace(id=67890),
            message=self.message(67890, ""),
            answer=AsyncMock(),
        )
        await self.callback_handler(handler)(callback)
        return callback

    async def open_members(self):
        from bot.excel_parser import RosterMember

        self.registry.sync_service_rosters({
            "sound": [
                RosterMember("Алексей", ("Микшер",)),
                RosterMember("Пётр", ("Пульт",)),
            ]
        })
        message = await self.open_contact_overview()
        return await self.press_contact(message, "👥 К списку ответственных")

    async def open_person(self, source, label):
        """Человек из «Состава» → карточка → «Привязать Telegram»."""
        card = await self.press_inline(
            source, label, "on_contact_person_choice"
        )
        return await self.press_inline(
            card.message, "🔄 Telegram", "on_member_card"
        )

    async def type_text(self, text):
        message = self.message(67890, text)
        await self.message_handler("on_service_parameter")(message)
        return message

    def test_member_list_marks_roster_bound_and_unlisted_people(self):
        async def run():
            members = await self.open_members()

            text = members.message.answer.await_args.args[0]
            self.assertIn("📊 Привязано 2 из 4", text)
            self.assertIn("⚠️ нет в списке", text)
            self.assertEqual(
                self.inline_labels(members.message),
                [
                    "✅ Алексей · @alex",
                    "⚪ Пётр · не привязан",
                    "✅ 🆕 Иван",
                    "⚠️ Мария · нет в списке",
                    "➕ Добавить участника",
                    "📊 Свод инф.",
                    "🗓 По датам графика",
                    "⬅️ К карточке служения",
                ],
            )

        asyncio.run(run())

    def test_member_summary_switches_months_and_returns_to_members(self):
        async def run():
            members = await self.open_members()
            self.registry.set_service_enabled(67890, "sound", True)
            self.registry.set_member_together(67890, "sound", "Алексей", "sound", "Пётр")
            summary = await self.press_inline(
                members.message, "📊 Свод инф.", "on_contact_navigation",
            )
            text = summary.message.answer.await_args.args[0]
            self.assertIn("🤝 Вместе · Пётр", text)
            self.assertIn("🤝 Вместе · Алексей", text)
            self.assertIn("ответственные", text)
            self.assertIn("Предыдущее служение: нет данных", text)
            self.assertNotIn("@alex", text)
            next_month = await self.press_inline(
                summary.message, "➡️ Следующий месяц", "on_contact_navigation",
            )
            current = await self.press_inline(
                next_month.message, "⬅️ Текущий месяц", "on_contact_navigation",
            )
            members = await self.press_inline(
                current.message, "⬅️ К ответственным", "on_contact_navigation",
            )
            self.assertIn("Состав", members.message.answer.await_args.args[0])

        asyncio.run(run())

    def test_member_summary_does_not_replace_newer_member_page(self):
        from bot import schedule_plan

        async def run():
            started = asyncio.Event()
            release = asyncio.Event()
            original_to_thread = asyncio.to_thread

            async def delayed_to_thread(func, *args, **kwargs):
                if func is schedule_plan.member_month_assignments:
                    started.set()
                    await release.wait()
                return await original_to_thread(func, *args, **kwargs)

            with patch("bot.handlers.MEMBER_PAGE_SIZE", 1):
                members = await self.open_members()
                with patch("bot.handlers.asyncio.to_thread", side_effect=delayed_to_thread):
                    summary_task = asyncio.create_task(self.press_inline(
                        members.message, "📊 Свод инф.", "on_contact_navigation",
                    ))
                    await asyncio.wait_for(started.wait(), timeout=2)
                    page = await self.press_inline(
                        members.message, "📋 Далее ➡️", "on_contact_navigation",
                    )
                    release.set()
                    summary = await summary_task
                self.assertIn("Состав", page.message.answer.await_args.args[0])
                summary.message.answer.assert_not_awaited()

        asyncio.run(run())

    def test_member_pair_conflict_keeps_card_accessible_for_telegram_repair(self):
        async def run():
            self.registry.set_service_enabled(67890, "sound", True)
            members = await self.open_members()
            with patch.object(self.registry, "member_together", side_effect=ValueError(
                    "У записей одного Telegram-аккаунта настроены разные пары. Проверьте привязки Telegram.")):
                card = await self.press_inline(members.message, "⚪ Пётр · не привязан", "on_contact_person_choice")
                self.assertIn("разные пары", card.message.answer.await_args.args[0])
                labels = [button.text for row in card.message.answer.await_args.kwargs["reply_markup"].inline_keyboard for button in row]
                self.assertIn("🔄 Telegram", labels)
                pair = await self.press_inline(card.message, "🤝 Вместе", "on_member_card")
                self.assertIn("разные пары", pair.message.answer.await_args.args[0])
                self.assertNotIn("не настроено", pair.message.answer.await_args.args[0])
                self.assertEqual(self.registry.list_member_together("sound"), [])
        asyncio.run(run())

    def test_member_together_layout_choose_confirm_remove_and_stale(self):
        async def run():
            self.registry.set_service_enabled(67890, "sound", True)
            members = await self.open_members()
            card = await self.press_inline(
                members.message, "⚪ Пётр · не привязан", "on_contact_person_choice",
            )
            rows = card.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            labels = [[button.text for button in row] for row in rows]
            self.assertEqual(labels, [
                ["🔄 Telegram", "✏️ Имя"], ["📝 Задачи", "🤝 Вместе"],
                ["📅 Свой день", "🔢 В месяц"], ["🗑 Удалить из состава"],
                ["⬅️ К составу", "? Справка"],
            ])
            pair = await self.press_inline(card.message, "🤝 Вместе", "on_member_card")
            services = await self.press_inline(pair.message, "Выбрать служение", "on_member_card")
            people = await self.press_inline(services.message, "ЗВУК", "on_member_card")
            confirm = await self.press_inline(people.message, "Алексей", "on_member_card")
            self.assertIsNone(self.registry.member_together("sound", "Пётр"))
            saved = await self.press_inline(confirm.message, "✅ Связать", "on_member_card")
            self.assertEqual(self.registry.member_together("sound", "Пётр")["name"], "Алексей")
            self.assertEqual(self.registry.member_together("sound", "Алексей")["name"], "Пётр")
            with patch.object(self.registry, "set_member_together", wraps=self.registry.set_member_together) as write:
                stale = await self.press_inline(confirm.message, "✅ Связать", "on_member_card")
                write.assert_not_called()
            self.assertIn("устарел", stale.answer.await_args.args[0])
            pair = await self.press_inline(saved.message, "🤝 Вместе", "on_member_card")
            deleting = await self.press_inline(pair.message, "Удалить связь", "on_member_card")
            self.assertIsNotNone(self.registry.member_together("sound", "Пётр"))
            await self.press_inline(deleting.message, "✅ Удалить связь", "on_member_card")
            self.assertIsNone(self.registry.member_together("sound", "Алексей"))
        asyncio.run(run())

    def test_pair_confirmation_cancelled_during_menu_cleanup_does_not_write(self):
        async def run():
            self.registry.set_service_enabled(67890, "sound", True)
            members = await self.open_members()
            card = await self.press_inline(members.message, "⚪ Пётр · не привязан", "on_contact_person_choice")
            pair = await self.press_inline(card.message, "🤝 Вместе", "on_member_card")
            services = await self.press_inline(pair.message, "Выбрать служение", "on_member_card")
            people = await self.press_inline(services.message, "ЗВУК", "on_member_card")
            confirm = await self.press_inline(people.message, "Алексей", "on_member_card")
            cancelled = False
            async def cancel(*args, **kwargs):
                nonlocal cancelled
                if not cancelled:
                    cancelled = True
                    await self.message_handler("on_start")(self.message(67890, "/start"))
            with patch("bot.handlers.clean_previous_message", side_effect=cancel), \
                    patch("bot.handlers.clean_previous_message_by_id", side_effect=cancel):
                with patch.object(self.registry, "set_member_together", wraps=self.registry.set_member_together) as write:
                    stale = await self.press_inline(confirm.message, "✅ Связать", "on_member_card")
                    write.assert_not_called()
            self.assertTrue(cancelled)
            self.assertIn("устарел", stale.answer.await_args.args[0])
            stale.message.answer.assert_not_awaited()
            self.assertIsNone(self.registry.member_together("sound", "Пётр"))
        asyncio.run(run())

    def test_pair_confirmation_does_not_replace_newer_selection_screen(self):
        async def run():
            self.registry.set_service_enabled(67890, "sound", True)
            members = await self.open_members()
            card = await self.press_inline(members.message, "⚪ Пётр · не привязан", "on_contact_person_choice")
            pair = await self.press_inline(card.message, "🤝 Вместе", "on_member_card")
            services = await self.press_inline(pair.message, "Выбрать служение", "on_member_card")
            people = await self.press_inline(services.message, "ЗВУК", "on_member_card")
            confirm = await self.press_inline(people.message, "Алексей", "on_member_card")
            cancelled = False
            async def cancel(*args, **kwargs):
                nonlocal cancelled
                if not cancelled:
                    cancelled = True
                    await self.press_inline(confirm.message, "⬅️ К выбору участника", "on_member_card")
            with patch("bot.handlers.clean_previous_message", side_effect=cancel), \
                    patch("bot.handlers.clean_previous_message_by_id", side_effect=cancel):
                with patch.object(self.registry, "set_member_together", wraps=self.registry.set_member_together) as write:
                    stale = await self.press_inline(confirm.message, "✅ Связать", "on_member_card")
                    write.assert_not_called()
            self.assertTrue(cancelled)
            self.assertIn("устарел", stale.answer.await_args.args[0])
            stale.message.answer.assert_not_awaited()
            self.assertIsNone(self.registry.member_together("sound", "Пётр"))
        asyncio.run(run())

    def test_pair_confirmation_back_restores_second_participant_page(self):
        for index in range(8):
            self.registry.bind_service_member(67890, "sound", f"Участник {index}",
                                               8000 + index, tasks=["звук"])
        async def run():
            self.registry.set_service_enabled(67890, "sound", True)
            members = await self.open_members()
            card = await self.press_inline(members.message, "⚪ Пётр · не привязан", "on_contact_person_choice")
            pair = await self.press_inline(card.message, "🤝 Вместе", "on_member_card")
            services = await self.press_inline(pair.message, "Выбрать служение", "on_member_card")
            first = await self.press_inline(services.message, "ЗВУК", "on_member_card")
            second = await self.press_inline(first.message, "Далее ➡️", "on_member_card")
            rows = second.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            expected = [[button.text for button in row] for row in rows]
            chosen = next(b.text for row in rows for b in row
                          if b.callback_data.startswith("mbr:pairchoose:"))
            confirm = await self.press_inline(second.message, chosen, "on_member_card")
            back = await self.press_inline(confirm.message, "⬅️ К выбору участника", "on_member_card")
            rows = back.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual([[button.text for button in row] for row in rows], expected)
            first_rows = first.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertNotEqual([[b.text for b in row] for row in first_rows], expected)
        asyncio.run(run())

    def test_pair_callbacks_from_old_messages_cannot_replace_or_save_current_screen(self):
        async def run():
            from itertools import count
            ids = count(10000)
            async def press(source, label, handler="on_member_card"):
                button = next(b for row in source.answer.await_args.kwargs["reply_markup"].inline_keyboard
                              for b in row if b.text == label)
                message = self.message(67890, "")
                message.message_id = source.answer.return_value.message_id
                message.answer.return_value = SimpleNamespace(message_id=next(ids))
                callback = SimpleNamespace(data=button.callback_data, from_user=SimpleNamespace(id=67890),
                                           message=message, answer=AsyncMock())
                await self.callback_handler(handler)(callback)
                return callback
            self.registry.set_service_enabled(67890, "sound", True)
            members = await self.open_members()
            card = await press(members.message, "⚪ Пётр · не привязан", "on_contact_person_choice")
            pair = await press(card.message, "🤝 Вместе")
            services = await press(pair.message, "Выбрать служение")
            people = await press(services.message, "ЗВУК")
            confirm = await press(people.message, "Алексей")
            with patch.object(self.registry, "set_member_together", wraps=self.registry.set_member_together) as write:
                old_help = await press(pair.message, "? Справка")
                self.assertIn("устарел", old_help.answer.await_args.args[0])
                old_help.message.answer.assert_not_awaited()
                # Current navigation remains usable even if Telegram kept the old messages.
                back = await press(confirm.message, "⬅️ К выбору участника")
                self.assertIn("Выберите участника", back.message.answer.await_args.args[0])
                stale = await press(confirm.message, "✅ Связать")
                self.assertIn("устарел", stale.answer.await_args.args[0])
                stale.message.answer.assert_not_awaited()
                write.assert_not_called()
            self.assertIsNone(self.registry.member_together("sound", "Пётр"))
        asyncio.run(run())

    def test_plan_overview_uses_published_pairs_and_working_dates_when_dirty(self):
        from bot import readiness, schedule_plan
        r = self.registry
        r.set_service_enabled(67890, "sound", True)
        one, two = (t["name"] for t in r.list_service_tasks("sound")[:2])
        for task in (one, two):
            r.set_service_task_enabled(67890, "sound", task, True)
            r.set_service_task_day(67890, "sound", task, 0)
        r.bind_service_member(67890, "sound", "A", 111, tasks=[one])
        r.bind_service_member(67890, "sound", "B", 222, tasks=[two])
        r.bind_service_member(67890, "sound", "Replacement", 333, tasks=[two])
        r.set_member_together(67890, "sound", "A", "sound", "B")
        year, month = readiness.target_month(datetime.now(self.context.timezone).date())
        key = f"{year:04d}-{month:02d}"
        day = readiness.month_sundays(year, month)[0].isoformat()
        keys = {p["name"]: p["key"] for p in r.readiness_people("sound")}
        slots = {day: {one: [keys["A"]], two: [keys["B"]]}}
        catalog = [{"name": t, "needed": 1, "max": 1, "day": 0} for t in (one, two)]
        r.save_schedule_draft("sound", key, run_id=None, dates=[day], tasks=catalog, slots=slots, last_served={})
        r.approve_schedule_plan(67890, "sound", key, slots, chat_id=None, message_id=None,
                               approved_slot_days={day: {one: {keys["A"]: 0}, two: {keys["B"]: 0}}})
        r.set_replacement("sound", day, two, "B", "Replacement", 333, "", "admin", 67890)
        async def run():
            for working in (False, True):
                if working:
                    r.set_service_task_day(67890, "sound", two, 1)
                callback = SimpleNamespace(data=f"rdy:plan:sound:{year:04d}{month:02d}",
                                           from_user=SimpleNamespace(id=67890), message=self.message(67890, ""),
                                           answer=AsyncMock())
                with patch("bot.handlers.schedule_plan.plan_summary", wraps=schedule_plan.plan_summary) as summary:
                    await self.callback_handler("on_readiness")(callback)
                    self.assertIs(summary.call_args.kwargs["draft"], working)
                texts = "\n".join(c.args[0] for c in callback.message.answer.await_args_list)
                self.assertIn("Совместное назначение не подтверждено", texts)
        asyncio.run(run())

    def test_outside_member_stays_saved_when_joint_draft_refresh_becomes_stale(self):
        from bot import readiness, schedule_plan
        from bot.service_registry import StaleDraftRefresh
        r = self.registry
        r.set_service_enabled(67890, "sound", True)
        year, month = readiness.target_month(datetime.now(self.context.timezone).date())
        key = f"{year:04d}-{month:02d}"
        days = [d.isoformat() for d in readiness.month_sundays(year, month)]
        run = r.create_readiness_run("sound", key, status="open", dates=days, poll_id="outside-stale")
        r.record_readiness_answer("outside-stale", 12345, "", "New member", days[:1])
        r.close_readiness_run(run["id"])
        run = r.get_readiness_run_by_id(run["id"])
        async def press(data):
            callback = SimpleNamespace(data=data, from_user=SimpleNamespace(id=67890),
                                       message=self.message(67890, ""), answer=AsyncMock())
            await self.callback_handler("on_readiness")(callback)
            return callback
        async def execute():
            original = await schedule_plan.build_draft(r, run, None, logging.getLogger("test-stale-member"))
            choice = await press(f"rdy:addm:sound:{year:04d}{month:02d}.12345")
            token = next(b.callback_data.rsplit(":", 1)[-1]
                         for row in choice.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
                         for b in row if b.callback_data.startswith("rdy:addms:"))
            await press(f"rdy:addmt:sound:{token}.0")
            with patch("bot.handlers.schedule_plan.build_draft", side_effect=StaleDraftRefresh("changed")):
                saved = await press(f"rdy:addms:sound:{token}")
            texts = "\n".join(c.args[0] for c in saved.message.answer.await_args_list)
            self.assertIn("New member в составе", texts)
            self.assertIn("Прежний график сохранён", texts)
            self.assertIn("Пересчитать», чтобы учесть нового участника", texts)
            self.assertIn(12345, {p["telegram_id"] for p in r.readiness_people("sound")})
            self.assertEqual(r.get_schedule_plan("sound", key)["slots"], original["slots"])
        asyncio.run(execute())

    def test_member_short_name_edit_reset_cancel_and_stale(self):
        async def run():
            members = await self.open_members()
            card = await self.press_inline(
                members.message, "⚪ Пётр · не привязан", "on_contact_person_choice",
            )
            edited = await self.press_inline(
                card.message, "✏️ Имя", "on_member_card",
            )
            self.assertIn("32 символов", "".join(
                call.args[0] for call in edited.message.answer.await_args_list if call.args
            ))
            invalid = await self.type_text("И" * 33)
            self.assertIn("не более 32", "".join(
                call.args[0] for call in invalid.answer.await_args_list if call.args
            ))
            saved = await self.type_text("Петя")
            self.assertEqual(self.registry.service_display_names("sound"), {"Пётр": "Петя"})
            again = await self.press_inline(saved, "✏️ Имя", "on_member_card")
            cancelled = await self.press_inline(
                again.message, "⬅️ К человеку", "on_member_card",
            )
            stale = SimpleNamespace(
                data=self.callback_data_list(again.message)[0],
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""), answer=AsyncMock(),
            )
            await self.callback_handler("on_member_card")(stale)
            self.assertIn("устарел", stale.answer.await_args.args[0])
            self.assertEqual(self.registry.service_display_names("sound")["Пётр"], "Петя")
            again = await self.press_inline(
                cancelled.message, "✏️ Имя", "on_member_card",
            )
            await self.press_inline(
                again.message, "🧹 Убрать короткое имя", "on_member_card",
            )
            self.assertEqual(self.registry.service_display_names("sound"), {})

        asyncio.run(run())

    def test_member_month_limit(self):
        async def run():
            members = await self.open_members()
            card = await self.press_inline(
                members.message, "⚪ Пётр · не привязан", "on_contact_person_choice"
            )
            self.assertIn(
                "🔢 Служений в месяц: как у служения — без лимита",
                card.message.answer.await_args.args[0],
            )
            choice = await self.press_inline(card.message, "🔢 В месяц", "on_member_card")
            manual = await self.press_inline(choice.message, "✏️ Вручную", "on_member_card")
            high = await self.press_inline(manual.message, "🔢 1", "on_member_card")
            result = await self.press_inline(high.message, "🔢 3", "on_member_card")
            self.assertIn(
                "🔢 Служений в месяц: 1–3 (личный)",
                result.message.answer.await_args.args[0],
            )
            person = next(
                item for item in self.registry.readiness_people("sound")
                if item["name"] == "Пётр"
            )
            self.assertEqual(person["month_limit"], (1, 3))
            choice = await self.press_inline(result.message, "🔢 В месяц", "on_member_card")
            await self.press_inline(choice.message, "↩️ Как у служения", "on_member_card")
            person = next(
                item for item in self.registry.readiness_people("sound")
                if item["name"] == "Пётр"
            )
            self.assertIsNone(person["month_limit"])

        asyncio.run(run())

    def test_excel_import_applies_only_disclosed_roster_changes_after_confirmation(self):
        from bot.excel_parser import ServiceAssignment, ServiceEvent

        actor = 67890
        self.registry.bind_service_member(actor, "sound", "Анна", 11111, tasks=("звук",))
        self.registry.bind_service_member(actor, "sound", "Борис", 22222, tasks=("звук",))
        self.registry.remove_service_member(actor, "sound", "Борис")
        self.registry.set_service_task_enabled(actor, "sound", "сборка", False)
        self.context.load_upcoming_service_events = AsyncMock(return_value=[
            ServiceEvent("sound", date(2026, 11, 1), (
                ServiceAssignment("Запись", "Анна"),
                ServiceAssignment("звук", "Борис"),
                ServiceAssignment("сборка", "Анна"),
                ServiceAssignment("Заметка", "", is_informational=True),
            )),
            ServiceEvent("sound", date(2026, 11, 4), (
                ServiceAssignment("Видеозапись", "Анна"),
            )),
            ServiceEvent("sound", date(2026, 12, 6), (
                ServiceAssignment("Чужая задача", "Анна"),
            )),
            ServiceEvent("kitchen", date(2026, 11, 1), (
                ServiceAssignment("Другая задача", "Вера"),
            )),
        ])

        async def press(data):
            message = self.message(actor, "")
            await self.callback_handler("on_excel_schedule")(SimpleNamespace(
                data=data, from_user=SimpleNamespace(id=actor),
                message=message, answer=AsyncMock(),
            ))
            return message

        async def run():
            preview = await press("xls:load:sound:202611")
            text = preview.answer.await_args.args[0]
            self.assertIn("Новая задача «Запись» — Анна", text)
            self.assertIn("Восстановится назначение «звук» — Борис", text)
            self.assertIn("Не воскресенье — пропущено в графике", text)
            self.assertIn("Изменения справочника в списке ниже сохранятся", text)
            self.assertIn("Новая задача «Видеозапись» — Анна", text)
            self.assertNotIn("Чужая задача", text)
            self.assertNotIn("Другая задача", text)
            self.assertNotIn("Запись", self.registry.list_user_tasks(11111, "sound"))
            self.assertNotIn("Борис", [p["name"] for p in self.registry.readiness_people("sound")])
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2026-11"))
            await press(next(data for data in self.callback_data_list(preview) if data.startswith("xls:no:")))
            self.assertNotIn("Запись", self.registry.list_user_tasks(11111, "sound"))

            preview = await press("xls:load:sound:202611")
            confirm = next(data for data in self.callback_data_list(preview) if data.startswith("xls:ok:"))
            self.registry.bind_service_member(actor, "sound", "Анна", 11112, tasks=("звук",))
            stale = await press(confirm)
            self.assertIn("загрузите Excel заново", stale.answer.await_args.args[0])
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2026-11"))
            self.assertNotIn("Запись", self.registry.list_user_tasks(11112, "sound"))

            preview = await press("xls:load:sound:202611")
            done = await press(next(
                data for data in self.callback_data_list(preview) if data.startswith("xls:ok:")
            ))
            self.assertIn("Справочник обновлён", "\n".join(call.args[0] for call in done.answer.await_args_list))
            people = {person["name"]: person for person in self.registry.readiness_people("sound")}
            self.assertEqual(people["Анна"]["tasks"], ["Видеозапись", "Запись", "звук"])
            self.assertEqual(people["Борис"]["tasks"], ["звук"])
            self.assertIsNone(people["Борис"]["telegram_id"])
            self.registry.bind_service_member(actor, "sound", "Анна", 11112)
            self.assertCountEqual(self.registry.list_user_tasks(11112, "sound"), ["Видеозапись", "Запись", "звук"])
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["approved"]["2026-11-01"], {"звук": ["Борис"], "Запись": ["Анна"], "Видеозапись": []})

        asyncio.run(run())

    def test_excel_import_warns_about_missing_kitchen_date_and_keeps_empty_week(self):
        from openpyxl import Workbook

        from bot.excel_parser import parse_service_events

        path = Path(self.temp_dir.name) / "december.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "ДЕКАБРЬ26"
        for row in (
            ["СОБРАНИЕ", None, "КУХНЯ", None, "КОФЕ", None],
            [date(2026, 12, 6), None, None, None, date(2026, 12, 6), None],
            [None, None, "старший", "Анна", None, None],
            [date(2026, 12, 13), None, date(2026, 12, 13), None],
            [None, None, "старший", "Борис"],
            [date(2026, 12, 20), None, date(2026, 12, 20), None],
            [date(2026, 12, 27), None, date(2026, 12, 27), None],
        ):
            sheet.append(row)
        workbook.save(path)
        workbook.close()
        events = parse_service_events(
            path, date(2026, 12, 1), self.context.debug_logger, self.registry.service_catalog(),
        )
        self.context.load_upcoming_service_events = AsyncMock(return_value=events["kitchen"])

        async def run():
            message = self.message(67890, "")
            await self.callback_handler("on_excel_schedule")(SimpleNamespace(
                data="xls:load:kitchen:202612", from_user=SimpleNamespace(id=67890),
                message=message, answer=AsyncMock(),
            ))
            preview = message.answer.await_args.args[0]
            self.assertIn("не найдены ожидаемые даты служения: 06.12.2026.", preview)
            self.assertIn("Проверьте заголовки дат в колонке «КУХНЯ»", preview)
            self.assertNotIn("Анна", preview)
            self.assertIsNone(self.registry.get_schedule_plan("kitchen", "2026-12"))

        asyncio.run(run())

    def test_excel_schedule_loads_month_as_final_plan(self):
        from bot.excel_parser import ServiceAssignment, ServiceEvent

        async def run():
            for task in ("звук", "сборка"):
                self.registry.set_service_task_schedule_label(67890, "sound", task, True)
            self.registry.add_service_admin(67890, "sound", 24680)
            self.registry.set_responsible_contact(
                67890, "sound", "звук", "Алексей", 11111, "alex"
            )
            self.context.load_upcoming_service_events = AsyncMock(return_value=[
                ServiceEvent("sound", date(2026, 11, 1), (
                    ServiceAssignment("звук", "Алексей"),
                    ServiceAssignment("сборка", "Пётр"),
                )),
                ServiceEvent("sound", date(2026, 11, 4), (
                    ServiceAssignment("спевка", "Вера"),
                )),
            ])

            def callback(data):
                return SimpleNamespace(
                    data=data, from_user=SimpleNamespace(id=24680),
                    message=self.message(24680, ""), answer=AsyncMock(),
                )

            screen = callback("service:service_excel:sound")
            await self.callback_handler("on_service_selected")(screen)
            text = "".join(
                call.args[0] for call in screen.message.answer.await_args_list
            )
            self.assertIn("ЗВУК › График › Загрузить с диска", text)
            self.assertIn(
                "график в БД бота не утверждён — напоминания приостановлены",
                text,
            )
            load = callback("xls:load:sound:202611")
            await self.callback_handler("on_excel_schedule")(load)
            preview = load.message.answer.await_args.args[0]
            self.assertIn("🗓 01.11", preview)
            self.assertIn("  🎚️ звук\n    • Алексей", preview)
            self.assertIn("  🧰 сборка\n    • Пётр", preview)
            self.assertNotIn("LINK:", preview)
            self.assertIn("Не привязаны к Telegram (напоминание не получат): Пётр",
                          preview)
            # Спевка в среду без своего дня задачи — пропущена с подсказкой.
            self.assertIn("ср 04.11 спевка", preview)
            buttons = {
                button.text: button.callback_data
                for row in load.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
            }
            cancel = callback(buttons["❌ Отмена"])
            await self.callback_handler("on_excel_schedule")(cancel)
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2026-11"))
            stale = callback(buttons["✅ Подтвердить"])
            await self.callback_handler("on_excel_schedule")(stale)
            self.assertIn("устарел", "".join(
                call.args[0] for call in stale.message.answer.await_args_list
            ))
            load = callback("xls:load:sound:202611")
            await self.callback_handler("on_excel_schedule")(load)
            ok = next(
                button.callback_data
                for row in load.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row if button.text == "✅ Подтвердить"
            )
            # Пока смотрели предпросмотр, график месяца поправили.
            self.registry.save_schedule_draft(
                "sound", "2026-11", run_id=None, dates=["2026-11-01"],
                tasks=[], slots={}, last_served={},
            )
            late = callback(ok)
            await self.callback_handler("on_excel_schedule")(late)
            self.assertIn("изменился после предпросмотра", "".join(
                call.args[0] for call in late.message.answer.await_args_list
            ))
            self.assertEqual(
                self.registry.get_schedule_plan("sound", "2026-11")["source"],
                "poll",
            )
            self.context.schedule_candidate_version = MagicMock(return_value="one")

            def loaded_source(**kwargs):
                kwargs["source_out"]["digest"] = self.context.schedule_candidate_version()
                return self.context.load_upcoming_service_events.return_value

            self.context.load_upcoming_service_events.side_effect = loaded_source
            load = callback("xls:load:sound:202611")
            await self.callback_handler("on_excel_schedule")(load)
            ok = next(
                button.callback_data
                for row in load.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row if button.text == "✅ Подтвердить"
            )
            self.context.schedule_candidate_version.return_value = "two"
            changed_candidate = callback(ok)
            await self.callback_handler("on_excel_schedule")(changed_candidate)
            self.assertIn("Excel изменился после предпросмотра", "".join(
                call.args[0]
                for call in changed_candidate.message.answer.await_args_list
            ))
            self.assertEqual(
                self.registry.get_schedule_plan("sound", "2026-11")["source"],
                "poll",
            )
            load = callback("xls:load:sound:202611")
            await self.callback_handler("on_excel_schedule")(load)
            ok = next(
                button.callback_data
                for row in load.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row if button.text == "✅ Подтвердить"
            )
            confirmed = callback(ok)
            await self.callback_handler("on_excel_schedule")(confirmed)
            self.assertIn(
                "График из Excel на ноябрь 2026 утверждён.",
                "".join(
                    call.args[0]
                    for call in confirmed.message.answer.await_args_list
                ),
            )
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["source"], "excel")
            self.assertEqual(plan["approved"], plan["slots"])
            self.assertEqual(plan["slots"]["2026-11-01"]["звук"], ["Алексей"])
            self.assertFalse(plan["dirty"])

        asyncio.run(run())

    def test_excel_preview_tracks_loaded_bytes_not_latest_manifest(self):
        async def run():
            def loaded_source(**kwargs):
                kwargs["source_out"]["digest"] = "loaded"
                return [ServiceEvent("sound", date(2026, 11, 1), (
                    ServiceAssignment("звук", "Алексей"),
                ))]

            self.context.load_upcoming_service_events = AsyncMock(side_effect=loaded_source)
            self.context.schedule_candidate_version = MagicMock(return_value="newer")

            def callback(data):
                return SimpleNamespace(
                    data=data, from_user=SimpleNamespace(id=67890),
                    message=self.message(67890, ""), answer=AsyncMock(),
                )

            load = callback("xls:load:sound:202611")
            await self.callback_handler("on_excel_schedule")(load)
            ok = next(
                button.callback_data
                for row in load.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row if button.text == "✅ Подтвердить"
            )
            confirm = callback(ok)
            await self.callback_handler("on_excel_schedule")(confirm)
            self.assertIn("Excel изменился после предпросмотра", "".join(
                call.args[0] for call in confirm.message.answer.await_args_list
            ))
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2026-11"))

        asyncio.run(run())

    def test_excel_import_cancelled_while_confirmation_waits_for_lock(self):
        from bot import readiness

        async def run():
            self.context.load_upcoming_service_events = AsyncMock(return_value=[
                ServiceEvent("sound", date(2026, 11, 1), (
                    ServiceAssignment("звук", "Алексей"),
                )),
            ])

            def callback(data):
                return SimpleNamespace(
                    data=data, from_user=SimpleNamespace(id=67890),
                    message=self.message(67890, ""), answer=AsyncMock(),
                )

            load = callback("xls:load:sound:202611")
            await self.callback_handler("on_excel_schedule")(load)
            buttons = {
                button.text: button.callback_data
                for row in load.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
            }
            async with readiness.service_lock("sound"):
                confirm = asyncio.create_task(self.callback_handler("on_excel_schedule")(
                    callback(buttons["✅ Подтвердить"])
                ))
                await asyncio.sleep(0)
                self.assertFalse(confirm.done())
                await self.callback_handler("on_excel_schedule")(
                    callback(buttons["❌ Отмена"])
                )
            await confirm
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2026-11"))

        asyncio.run(run())

    def test_excel_import_preserves_source_date_over_personal_day(self):
        from bot import schedule_plan
        from bot.excel_parser import RosterMember, ServiceAssignment, ServiceEvent

        async def run():
            self.registry.add_service_admin(67890, "sound", 24680)
            self.registry.sync_service_rosters({
                "sound": [RosterMember("Алексей", ("звук",))],
            })
            self.registry.set_responsible_contact(
                67890, "sound", "звук", "Алексей", 11111, "alex"
            )
            self.registry.set_service_member_day(
                67890, "sound", "Алексей", -3
            )
            self.context.load_upcoming_service_events = AsyncMock(return_value=[
                ServiceEvent("sound", date(2026, 11, 8), (
                    ServiceAssignment("звук", "Алексей"),
                )),
            ])

            def callback(data):
                return SimpleNamespace(
                    data=data, from_user=SimpleNamespace(id=24680),
                    message=self.message(24680, ""), answer=AsyncMock(),
                )

            load = callback("xls:load:sound:202611")
            await self.callback_handler("on_excel_schedule")(load)
            with self.subTest(stage="preview"):
                preview = load.message.answer.await_args.args[0]
                self.assertIn("🗓 08.11", preview)
                self.assertIn("🗓 08.11\n  • Алексей", preview)
                self.assertNotIn("🎚️ звук", preview)
            confirm = next(
                button.callback_data
                for row in load.message.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith("xls:ok:sound:")
            )
            await self.callback_handler("on_excel_schedule")(callback(confirm))

            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertIsNotNone(plan)
            self.assertEqual(plan["source"], "excel")
            self.assertEqual(plan["approved"], plan["slots"])
            with self.subTest(stage="approved_day"):
                self.assertEqual(
                    plan["approved_slot_days"]["2026-11-08"]["звук"]["Алексей"],
                    0,
                )
            with self.subTest(stage="history_day"):
                self.assertEqual(
                    plan["served_offsets"].get("2026-11-08", {}).get("Алексей", 0),
                    0,
                )
            with self.subTest(stage="reminder_events"):
                self.assertEqual(
                    [
                        (item.event_date, assignment.name)
                        for item in schedule_plan.plan_events(
                            plan, self.registry.readiness_people("sound")
                        )
                        for assignment in item.assignments
                    ],
                    [(date(2026, 11, 8), "Алексей")],
                )

        asyncio.run(run())

    def test_member_week_tasks(self):
        async def run():
            members = await self.open_members()
            self.registry.set_service_member_tasks(
                67890, "sound", "Пётр", ["звук", "сборка"]
            )
            card = await self.press_inline(
                members.message, "⚪ Пётр · не привязан", "on_contact_person_choice"
            )
            self.assertIn(
                "🔗 В одну неделю: как у служения — нет",
                card.message.answer.await_args.args[0],
            )
            week = await self.press_inline(
                card.message, "🔗 В одну неделю", "on_member_card"
            )
            one = await self.press_inline(week.message, "⬜ звук", "on_member_card")
            refused = await self.press_inline(
                one.message, "✅ Сохранить", "on_member_card"
            )
            self.assertIn(
                "хотя бы две", refused.message.answer.await_args.args[0]
            )
            two = await self.press_inline(
                refused.message, "⬜ сборка", "on_member_card"
            )
            saved = await self.press_inline(two.message, "✅ Сохранить", "on_member_card")
            self.assertIn(
                "✅ В одну неделю: звук + сборка (личное)",
                saved.message.answer.await_args.args[0],
            )
            person = next(
                item for item in self.registry.readiness_people("sound")
                if item["name"] == "Пётр"
            )
            self.assertEqual(person["week_tasks"], ["звук", "сборка"])
            week = await self.press_inline(
                saved.message, "🔗 В одну неделю", "on_member_card"
            )
            await self.press_inline(week.message, "↩️ Как у служения", "on_member_card")
            person = next(
                item for item in self.registry.readiness_people("sound")
                if item["name"] == "Пётр"
            )
            self.assertIsNone(person["week_tasks"])

        asyncio.run(run())

    def test_task_same_week_flag(self):
        async def run():
            opened = SimpleNamespace(
                data="svc_tasks:open:sound",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_service_tasks")(opened)
            week = await self._click(
                opened.message,
                lambda button: button.text == "🔗 В одну неделю",
                actor_id=67890,
            )
            toggled = await self._click(
                week.message, lambda button: button.text == "⬜ звук",
                actor_id=67890,
            )
            self.assertIn(
                "✅ «звук» в связке 🔗", toggled.message.answer.await_args.args[0]
            )
            self.assertTrue(next(
                task for task in self.registry.list_service_tasks("sound")
                if task["name"] == "звук"
            )["same_week"])
            back = await self._click(
                toggled.message, lambda button: button.text == "⬅️ К задачам",
                actor_id=67890,
            )
            self.assertIn("🎚️ звук · 🔗", back.message.answer.await_args.args[0])

        asyncio.run(run())

    def test_username_middleware_passes_the_selected_task_ids(self):
        from bot.identity_rehearsal import prepare_test_catalog

        prepare_test_catalog(self.registry)
        self.registry.add_username_binding(67890, "sound", "А", "звук", "task_guest")
        self.registry.add_username_binding(67890, "sound", "Б", "", "team_guest", ["звук", "сборка"])
        middleware = next(
            item for item in self.admin_router.message.outer_middleware
            if item.__name__ == "username_binding_middleware"
        )
        for account, username, tasks in ((111, "task_guest", ["звук"]), (222, "team_guest", ["звук", "сборка"])):
            user = SimpleNamespace(id=account, username=username, is_bot=False)
            asyncio.run(middleware(AsyncMock(), SimpleNamespace(from_user=user), {}))
            self.assertCountEqual(self.registry.list_user_tasks(account, "sound"), tasks)
        self.assertEqual(self.registry.pending_usernames(), set())

    def test_member_binding_by_username_only(self):
        async def run():
            members = await self.open_members()
            person = await self.open_person(members.message, "⚪ Пётр · не привязан")
            self.assertIn(
                "или только @username", person.message.answer.await_args.args[0]
            )
            confirmation = await self.type_text("@Petr_New")
            text = confirmation.answer.await_args.args[0]
            self.assertIn("привязать «Пётр» (все его задачи служения) к @Petr_New", text)
            self.assertIn("Бот ещё не видел", text)
            result = await self.press_inline(
                confirmation, "✅ Подтвердить", "on_username_binding"
            )
            self.assertIn(
                "привяжется к @Petr_New", result.message.answer.await_args.args[0]
            )
            self.assertEqual(self.registry.username_binding("sound", "Пётр"), "Petr_New")

            # Человек пишет боту (username в другом регистре) — привязан,
            # админу приходит сообщение.
            middleware = next(
                item for item in self.admin_router.message.outer_middleware
                if item.__name__ == "username_binding_middleware"
            )
            handler = AsyncMock()
            event = SimpleNamespace(
                from_user=SimpleNamespace(id=77777, username="petr_new", is_bot=False)
            )
            await middleware(handler, event, {})
            handler.assert_awaited_once()
            member = next(
                item for item in self.registry.list_service_members("sound")
                if item["name"] == "Пётр"
            )
            self.assertEqual(member["telegram_id"], 77777)
            self.assertIsNone(self.registry.username_binding("sound", "Пётр"))
            sent = self.context.bot.send_message.await_args.kwargs
            self.assertEqual(sent["chat_id"], 67890)
            self.assertIn("«Пётр» привязан(а)", sent["text"])

            # Username ушёл к другому и вернулся — снова за первым.
            for user_id in (88888, 77777):
                await middleware(handler, SimpleNamespace(
                    from_user=SimpleNamespace(
                        id=user_id, username="petr_new", is_bot=False
                    )
                ), {})
            self.assertEqual(self.registry.known_telegram_id("petr_new"), 77777)

            # Повторное сообщение — привязок больше нет.
            self.context.bot.send_message.reset_mock()
            await middleware(handler, event, {})
            self.context.bot.send_message.assert_not_awaited()

            # Уже знакомый боту @username — сразу обычное подтверждение с ID.
            await self.open_person(
                (await self.open_members()).message, "⚠️ Мария · нет в списке"
            )
            confirmation = await self.type_text("@petr_new")
            self.assertIn("77777", confirmation.answer.await_args.args[0])

            # Пришедший уже привязан к другому имени — не перепривязывается.
            await self.open_person(
                (await self.open_members()).message, "⚠️ Мария · нет в списке"
            )
            await self.press_inline(
                await self.type_text("@petr_alt"), "✅ Подтвердить",
                "on_username_binding",
            )
            await middleware(handler, SimpleNamespace(
                from_user=SimpleNamespace(id=77777, username="petr_alt", is_bot=False)
            ), {})
            self.assertIn(
                "уже привязан к «Пётр»",
                self.context.bot.send_message.await_args.kwargs["text"],
            )
            # Смена Telegram по @username — в карточке и текущий, и ожидаемый.
            self.registry.add_username_binding(67890, "sound", "Пётр", "", "petr_next")
            card = await self.press_inline(
                (await self.open_members()).message, "✅ Пётр · @petr_alt",
                "on_contact_person_choice",
            )
            self.assertIn(
                "Telegram: @petr_alt\n⏳ ждёт @petr_next",
                card.message.answer.await_args.args[0],
            )
            self.assertNotIn(
                ("Мария", 77777),
                {
                    (item["name"], item["telegram_id"])
                    for item in self.registry.list_service_members("sound")
                },
            )

        asyncio.run(run())

    def test_member_binding_covers_all_schedule_tasks(self):
        async def run():
            members = await self.open_members()
            person = await self.open_person(
                members.message, "⚠️ Мария · нет в списке"
            )
            prompt = person.message.answer.await_args
            self.assertIn("все его задачи служения", prompt.args[0])
            keyboard = prompt.kwargs["reply_markup"].keyboard
            self.assertEqual(keyboard[1][0].text, "⬅️ Назад")

            confirmation = await self.type_text("55555 @maria_x")
            self.assertIn(
                "привязать «Мария» во всех задачах служения",
                confirmation.answer.await_args.args[0],
            )
            result = await self.press_inline(
                confirmation, "✅ Подтвердить", "on_shared_admin_confirmation"
            )

            text = result.message.answer.await_args.args[0]
            self.assertIn("«Мария» связан", text)
            self.assertIn("во всех задачах", text)
            self.assertIn("ЗВУК › 👥 Состав", text)
            contacts = {
                (contact["task"], contact["name"]): contact["telegram_id"]
                for contact in self.registry.list_responsible_contacts(
                    67890, "sound"
                )
            }
            self.assertEqual(contacts[("Микшер", "Мария")], 55555)
            member = next(
                item for item in self.registry.list_service_members("sound")
                if item["name"] == "Мария"
            )
            self.assertEqual(member["telegram_id"], 55555)

        asyncio.run(run())

    def test_member_user_step_back_and_cancel_return_to_people(self):
        async def run():
            members = await self.open_members()
            await self.open_person(members.message, "⚪ Пётр · не привязан")
            back = await self.type_text("⬅️ Назад")
            self.assertIn("👥 Состав", back.answer.await_args.args[0])
            self.assertEqual(
                self.registry.list_responsible_contacts(67890, "sound")[0][
                    "name"
                ],
                "Алексей",
            )

            await self.open_person(back, "⚪ Пётр · не привязан")
            cancel = self.message(67890, "/cancel")
            await self.message_handler("on_cancel_service_command")(cancel)
            calls = [call.args[0] for call in cancel.answer.await_args_list]
            self.assertIn("↩️ Шаг отменён.", calls[0])
            self.assertIn("👥 Состав", calls[-1])

            stale = await self.type_text("55555")
            self.assertNotIn("Подтвердить", str(stale.answer.await_args))

        asyncio.run(run())

    def test_member_card_edits_tasks_and_removes(self):
        from bot.excel_parser import RosterMember

        async def run():
            members = await self.open_members()
            card = await self.press_inline(
                members.message, "⚪ Пётр · не привязан",
                "on_contact_person_choice",
            )
            text = card.message.answer.await_args.args[0]
            self.assertIn("👤 ЗВУК › Состав › Пётр", text)
            self.assertIn("Задачи: Пульт", text)
            tasks = await self.press_inline(
                card.message, "📝 Задачи", "on_member_card"
            )
            labels = self.inline_labels(tasks.message)
            self.assertIn("⬜ звук", labels)
            toggled = await self.press_inline(
                tasks.message, "⬜ звук", "on_member_card"
            )
            saved = await self.press_inline(
                toggled.message, "✅ Сохранить", "on_member_card"
            )
            self.assertIn(
                "✅ Задачи сохранены: звук",
                saved.message.answer.await_args.args[0],
            )
            # «Списки» больше не меняют задачи, заданные в боте.
            self.registry.sync_service_rosters({"sound": [
                RosterMember("Алексей", ("Микшер",)),
                RosterMember("Пётр", ("Пульт",)),
            ]})
            peter = next(
                item for item in self.registry.list_service_members("sound")
                if item["name"] == "Пётр"
            )
            self.assertEqual(peter["tasks"], ["звук"])
            self.assertTrue(peter["tasks_manual"])

            day = await self.press_inline(
                saved.message, "📅 Свой день", "on_member_card"
            )
            chosen = await self.press_inline(
                day.message, "📅 чт (вс -3)", "on_member_card"
            )
            self.assertIn(
                "✅ День служения: чт (вс -3)",
                chosen.message.answer.await_args.args[0],
            )
            ask = await self.press_inline(
                chosen.message, "🗑 Удалить из состава", "on_member_card"
            )
            self.assertIn("Убрать «Пётр»", ask.message.answer.await_args.args[0])
            done = await self.press_inline(
                ask.message, "✅ Да, убрать", "on_member_card"
            )
            text = done.message.answer.await_args.args[0]
            self.assertIn("убран(а) из состава", text)
            self.assertIn("бот его больше не вернёт", text)
            self.assertNotIn(
                "Пётр",
                [item["name"] for item in self.registry.list_service_members("sound")],
            )
            stale = await self.press_inline(
                ask.message, "✅ Да, убрать", "on_member_card"
            )
            self.assertIn("устарел", stale.answer.await_args.args[0])

        asyncio.run(run())

    def test_member_can_be_added_beyond_the_roster(self):
        async def run():
            members = await self.open_members()
            await self.press_contact(members.message, "➕ Добавить участника")
            prompt = await self.type_text("Новый   Человек")
            self.assertIn("«Новый Человек»", prompt.answer.await_args.args[0])
            confirmation = await self.type_text("77777")
            await self.press_inline(
                confirmation, "✅ Подтвердить", "on_shared_admin_confirmation"
            )

            member = next(
                item for item in self.registry.list_service_members("sound")
                if item["name"] == "Новый Человек"
            )
            self.assertEqual(member["telegram_id"], 77777)
            self.assertFalse(member["in_list"])

        asyncio.run(run())

    def test_replacement_week_separates_days_and_tasks(self):
        self.registry.set_service_task_enabled(67890, "sound", "спевка", True)
        for task in ("спевка", "звук", "сборка"):
            self.registry.set_service_task_schedule_label(67890, "sound", task, True)
        today = datetime.now(ZoneInfo("UTC")).date()
        sunday = today + timedelta(days=(6 - today.weekday()) % 7 + 7)
        friday = sunday - timedelta(days=2)
        following_sunday = sunday + timedelta(days=7)
        self.context.load_upcoming_service_events = AsyncMock(return_value=[
            ServiceEvent(
                "sound", friday,
                (ServiceAssignment("спевка", "Елисей"),),
            ),
            ServiceEvent(
                "sound", sunday,
                (
                    ServiceAssignment("звук", "Василий"),
                    ServiceAssignment("сборка", "Матвей"),
                ),
            ),
            ServiceEvent(
                "sound", following_sunday,
                (ServiceAssignment("звук", "Алексей"),),
            ),
        ])

        async def run():
            open_callback = SimpleNamespace(
                data="rdy:repl:sound",
                from_user=SimpleNamespace(id=67890),
                message=self.message(67890, ""),
                answer=AsyncMock(),
            )
            await self.callback_handler("on_readiness")(open_callback)
            date_screen = open_callback.message
            week_button = next(
                button
                for row in date_screen.answer.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
                if button.callback_data.startswith("rpl:")
                and ":week:" in button.callback_data
            )
            week_callback = SimpleNamespace(
                data=week_button.callback_data,
                from_user=SimpleNamespace(id=67890),
                message=date_screen,
                answer=AsyncMock(),
            )
            await self.callback_handler("on_replace_action")(week_callback)
            text = week_callback.message.answer.await_args.args[0]
            self.assertIn(
                f"  пт {friday:%d.%m}\n"
                "    🎶 спевка\n      • Елисей\n"
                f"  вс {sunday:%d.%m}\n",
                text,
            )
            self.assertIn("    🎚️ звук\n      • Василий\n", text)
            self.assertIn("    🧰 сборка\n      • Матвей\n", text)
            for name in ("Елисей", "Василий", "Матвей"):
                self.assertEqual(text.count(name), 1)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()

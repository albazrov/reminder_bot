import asyncio
import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardMarkup

from bot import schedule_plan
from bot.handlers import register
from bot.presentation import display_name, person_label
from bot.schedule_plan import (
    excel_text, month_overview, plan_events, publication_text, workload_lines,
)
from bot.service_registry import ServiceRegistry
from bot.ui import plain_text, render_screen_chunks, visible_units


class ServiceScreensTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.registry = ServiceRegistry(Path(self.tmp.name) / "registry.sqlite3")
        self.registry.initialize(1001, -10001)
        self.registry.set_group_chat(1001, "sound", -10055, enabled=True)
        self.registry.add_service_admin(1001, "sound", 2001)
        self.now = datetime(2026, 11, 10, 12, tzinfo=ZoneInfo("Europe/Moscow"))
        self.context = SimpleNamespace(
            interaction_logger=MagicMock(), debug_logger=MagicMock(),
            admin_id=1001, group_chat_id=-10001, timezone=self.now.tzinfo,
            service_registry=self.registry,
            bot=SimpleNamespace(
                send_message=AsyncMock(), delete_message=AsyncMock(), send_document=AsyncMock(),
            ),
            load_service_task_assignments=AsyncMock(return_value={}),
            load_upcoming_service_events=AsyncMock(return_value=[]),
        )
        dispatcher = SimpleNamespace(include_router=MagicMock())
        register(dispatcher, self.context)
        self.router = dispatcher.include_router.call_args_list[0].args[0]

    def message(self, actor=1001, text=""):
        return SimpleNamespace(
            from_user=SimpleNamespace(id=actor),
            chat=SimpleNamespace(type="private", id=actor), text=text,
            answer=AsyncMock(), users_shared=None, chat_shared=None,
        )

    async def press(self, data, actor=1001, *, source_id=None, response_id=None):
        prefix = {
            "rdy": "on_readiness", "service": "on_service_selected",
            "disable": "on_service_disable", "mbr": "on_member_card",
            "xls": "on_excel_schedule", "rpl": "on_replace_action",
            "spub": "on_schedule_publication", "gpng": "on_graph_png",
        }[data.split(":")[0]]
        callback = SimpleNamespace(
            data=data, from_user=SimpleNamespace(id=actor),
            message=self.message(actor), answer=AsyncMock(),
        )
        if source_id is not None:
            callback.message.message_id = source_id
        if response_id is not None:
            callback.message.answer.return_value = SimpleNamespace(message_id=response_id)
        handler = next(
            item.callback for item in self.router.callback_query.handlers
            if item.callback.__name__ == prefix
        )
        with patch("bot.handlers.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now
            await handler(callback)
        return callback

    @staticmethod
    def buttons(callback):
        markup = callback.message.answer.await_args.kwargs.get("reply_markup")
        return [
            item for row in markup.inline_keyboard for item in row
        ] if markup else []

    @staticmethod
    def text(callback):
        return "\n".join(
            item.args[0] for item in callback.message.answer.await_args_list
            if item.args
        )

    def plan(self, slots, *, approved=True, month="2026-11", tasks=None):
        self.registry.save_schedule_draft(
            "sound", month, run_id=None, dates=list(slots),
            tasks=tasks or [{"name": "Микшер", "needed": 1}],
            slots=slots, last_served={},
        )
        if approved:
            self.registry.approve_schedule_plan(
                1001, "sound", month, slots, chat_id=None, message_id=None,
            )

    def overview(self):
        return plain_text(month_overview(
            self.registry, 1001, "sound", self.now.date(),
        ))

    def test_max_settings_issue_code_and_confirm_replacement(self):
        import re

        from bot.max_api import LINK_COMMAND
        from tests.test_max_api import mock_max

        self.registry.max_client, _, _ = mock_max()

        async def run():
            menu = await self.press("service:service_chat:sound", actor=2001)
            self.assertEqual(
                [button.text for button in self.buttons(menu)],
                ["Telegram", "MAX", "⬅️ К настройкам", "? справка"],
            )
            self.assertIn("MAX · чат ещё не назначен", self.text(menu))

            async def get_code():
                page = await self.press("service:service_max:sound", actor=2001)
                self.assertEqual(
                    [button.text for button in self.buttons(page)], ["⬅️ К групповому чату"],
                )
                match = re.search(LINK_COMMAND.pattern, plain_text(self.text(page)))
                self.assertIsNotNone(match)
                return match[1]

            self.registry.redeem_max_link_code(await get_code(), -9001, "Прежний чат")
            self.registry.redeem_max_link_code(await get_code(), -9002, "Новый чат")
            pending = self.registry.pending_max_link(2001, "sound")
            menu = await self.press("service:service_max:sound", actor=2001, response_id=501)
            self.assertEqual(self.registry.pending_max_link(2001, "sound"), pending)
            self.assertIn("MAX · «Прежний чат»", self.text(menu))
            self.assertIn("«Новый чат»", self.text(menu))
            confirm = next(
                button for button in self.buttons(menu) if button.text == "✅ Подтвердить замену"
            )
            await self.press(confirm.callback_data, actor=3001)
            self.assertEqual(self.registry.get_service("sound")["max_chat_id"], -9001)
            from contextlib import asynccontextmanager
            entered, release = asyncio.Event(), asyncio.Event()

            @asynccontextmanager
            async def waiting_lock(_service_id):
                entered.set()
                await release.wait()
                yield

            with patch("bot.readiness.service_lock", waiting_lock):
                attempt = asyncio.create_task(self.press(confirm.callback_data, actor=2001, source_id=501))
                await asyncio.wait_for(entered.wait(), 3)
                await self.press("service:service_chat:sound", actor=2001, response_id=502)
                release.set()
                stale = await attempt
            self.assertIn("устарел", str(stale.answer.await_args))
            self.assertEqual(self.registry.get_service("sound")["max_chat_id"], -9001)
            await self.press(confirm.callback_data, actor=2001, source_id=502)
            self.assertEqual(self.registry.get_service("sound")["max_chat_id"], -9002)

        asyncio.run(run())

    def test_disabled_max_service_can_be_enabled_only_by_its_admin(self):
        async def run():
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(2001, "sound"), -9001, "Команда",
            )
            self.registry.set_group_chat(1001, "sound", None, enabled=False)
            menu = await self.press("service:service_chat:sound", actor=2001, response_id=501)
            button = next(b for b in self.buttons(menu) if b.text == "Включить служение")
            await self.press(button.callback_data, actor=3001)
            self.assertFalse(self.registry.get_service("sound")["enabled"])
            await self.press("service:service_chat:sound", actor=2001, source_id=501, response_id=502)
            stale = await self.press(button.callback_data, actor=2001, source_id=501)
            self.assertFalse(self.registry.get_service("sound")["enabled"])
            stale.message.answer.assert_not_awaited()
            menu = await self.press(button.callback_data, actor=2001, source_id=502)
            service = self.registry.get_service("sound")
            self.assertTrue(service["enabled"])
            self.assertIsNone(service["group_chat_id"])
            self.assertEqual(service["max_chat_id"], -9001)
            self.assertNotIn("Включить служение", [b.text for b in self.buttons(menu)])

        asyncio.run(run())

    def test_poll_card_keeps_current_range_after_settings_change(self):
        from bot import readiness
        from bot.excel_parser import RosterMember

        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Анна", ("звук",)),
        ]})
        self.registry.set_readiness_settings(
            1001, "sound", day_from=-3, day_to=1,
        )
        self.context.bot.send_message.return_value = SimpleNamespace(message_id=11)
        self.context.bot.send_poll = AsyncMock(return_value=SimpleNamespace(
            message_id=12, poll=SimpleNamespace(id="range-poll"),
        ))

        async def run():
            await readiness.launch_run(
                self.context.bot, self.registry, self.registry.get_service("sound"),
                2026, 12, self.now, self.now.tzinfo,
                self.context.debug_logger, 4096,
            )
            self.registry.set_readiness_settings(
                1001, "sound", day_from=0, day_to=0,
            )
            card = await self.press("rdy:open:sound")
            text = self.text(card)
            self.assertIn("Варианты текущего опроса: диапазоны", text)
            self.assertIn("варианты — даты и задачи", text)
            formats = await self.press("rdy:format:sound")
            self.assertIn("Даты и задачи", self.text(formats))

        asyncio.run(run())

    def test_graph_uses_approved_copy_replacements_and_no_excel(self):
        async def run():
            self.registry.set_responsible_contact(
                1001, "sound", "Микшер", "Алексей Полный", 3001,
            )
            self.registry.set_responsible_contact(
                1001, "sound", "Микшер", "Мария Полная", 3002,
            )
            self.registry.set_service_member_short_name(
                1001, "sound", "Мария Полная", "Мария",
            )
            self.plan({"2026-11-15": {"Микшер": ["Алексей Полный"]}})
            self.plan(
                {"2026-11-15": {"Микшер": ["Черновик"]}}, approved=False,
            )
            self.registry.set_replacement(
                "sound", "2026-11-15", "Микшер", "Алексей Полный",
                "Мария Полная", 3002, "", "admin", 1001,
            )
            with self.registry._connection() as connection:
                before = list(connection.iterdump())
            shown = await self.press("rdy:month:sound", 2001, response_id=601)
            text = self.text(shown)
            self.assertIn("ЗВУК › График", text)
            self.assertIn('🗓 15.11\n  • <a href="tg://user?id=3002">Мария</a>', text)
            self.assertIn("Мария", text)
            self.assertNotIn("Мария Полная", text)
            self.assertNotIn("Алексей Полный", text)
            self.assertNotIn("Черновик", text)
            self.assertIn("неутверждённые правки", text)
            self.context.bot.send_document.assert_not_awaited()
            self.context.bot.send_document.return_value = SimpleNamespace(message_id=602)
            await self.press("gpng:sound:202611", 2001, source_id=601)
            self.context.bot.send_document.assert_awaited_once()
            recipient, document = self.context.bot.send_document.await_args.args
            self.assertEqual(recipient, 2001)
            self.assertEqual(document.filename, "sound-2026-11.png")
            self.assertTrue(document.data.startswith(b"\x89PNG\r\n\x1a\n"))
            rows = shown.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual(
                [[button.text for button in row] for row in rows],
                [
                    ["✓ Нояб 2026", "Дек 2026 →", "Янв 2027 →"],
                    ["✏️ Изменить", "🔁 Замены", "🖼 картинка"],
                    ["🗳 Опрос", "🧮 Авто", "📥 Yandex", "📝 Тексты"],
                    ["📊 Сводка", "📤 Отправить", "⚙️ Вид"],
                    ["⬅️ К служению", "❓ Справка"],
                ],
            )
            self.assertIn(
                "rdy:pedit:sound:202611",
                [item.callback_data for item in self.buttons(shown)],
            )
            self.context.load_upcoming_service_events.assert_not_awaited()
            self.context.load_service_task_assignments.assert_not_awaited()
            with self.registry._connection() as connection:
                # UI may persist navigation hints, never business data.
                after = [
                    line for line in connection.iterdump()
                    if "INSERT INTO \"nav_hints\"" not in line
                ]
            self.assertEqual(
                [line for line in before if "INSERT INTO \"nav_hints\"" not in line],
                after,
            )
            poll = await self.press("rdy:open:sound", 2001)
            self.assertIn("График › Опрос", self.text(poll))
            self.assertIn("rdy:month:sound", [b.callback_data for b in self.buttons(poll)])
            back = await self.press("rdy:month:sound", 2001)
            self.assertIn("🗓 15.11\n", self.text(back))
            denied = await self.press("rdy:month:sound", 9999)
            self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])

        asyncio.run(run())

    def test_long_service_text_buttons_round_trip_and_check_permissions(self):
        service = "a" * 30
        with self.registry._connection() as db:
            db.execute(
                "INSERT INTO services(id, name, aliases_json, assignment_layout) VALUES (?, ?, '[]', 'single')",
                (service, "Длинное имя"),
            )
        self.registry.set_readiness_phrase(1001, service, "free_days_vote", "Ответьте")

        async def run():
            async def click(screen, prefix):
                buttons = self.buttons(screen)
                self.assertTrue(all(len(b.callback_data.encode()) <= 64 for b in buttons))
                return await self.press(next(b.callback_data for b in buttons if b.text.startswith(prefix)))

            phrases = await self.press(f"rdy:phr:{service}:~202701.0")
            phrase = await click(phrases, "🔤 Ответьте")
            edit = await click(phrase, "✏️ Изменить")
            phrase = await click(edit, "⬅️ Назад")
            reset = next(b.callback_data for b in self.buttons(phrase) if "Вернуть встроенный" in b.text)
            denied = await self.press(reset, 9999)
            self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])
            self.assertEqual(self.registry.get_readiness_settings(service)["phrases"]["free_days_vote"], "Ответьте")
            restored = await self.press(reset)
            self.assertNotIn("free_days_vote", self.registry.get_readiness_settings(service)["phrases"])
            phrases = await click(restored, "⬅️ К фразам")
            texts = await click(phrases, "⬅️ К текстам")
            self.assertEqual(self.buttons(texts)[-1].callback_data, f"rdy:month:{service}:202701.0")
            stale = await self.press("rdy:tplreset:!unknown:ph.free_days_vote~202701.0")
            self.assertIn("заново", stale.answer.await_args.args[0])

        asyncio.run(run())

    def test_graph_template_access_revoked_while_removing_previous_menu(self):
        async def run():
            async def revoke(*args, **kwargs):
                self.registry.remove_service_admin(1001, "sound", 2001)

            with patch("bot.handlers.clean_previous_message", side_effect=revoke):
                denied = await self.press("rdy:tpl:sound:intro~202701.0", 2001)
            self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])
            self.assertFalse(self.text(denied))

        asyncio.run(run())

    def test_texts_shorten_return_buttons_for_long_catalog_ids(self):
        service = "b" * 56
        with self.registry._connection() as db:
            db.execute(
                "INSERT INTO services(id, name, aliases_json, assignment_layout) VALUES (?, ?, '[]', 'single')",
                (service, "Длинное имя"),
            )

        async def run():
            from hashlib import sha256
            ref = "!" + sha256(service.encode()).hexdigest()[:16]
            for suffix, target in [(":~202701.0", f"rdy:month:{ref}:202701.0"), ("", f"rdy:open:{ref}")]:
                screen = await self.press(f"rdy:texts:{ref}{suffix}")
                self.assertEqual(self.buttons(screen)[-1].callback_data, target)
                denied = await self.press(target, 9999)
                self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])

        asyncio.run(run())

    def test_graph_texts_preserve_origin_through_template_and_phrase(self):
        async def run():
            async def click(screen, prefix):
                button = next(b for b in self.buttons(screen) if b.text.startswith(prefix))
                self.assertLessEqual(len(button.callback_data.encode()), 64)
                return await self.press(button.callback_data, 2001)

            graph = await self.press("rdy:month:sound:202701.0", 2001)
            texts = await click(graph, "📝 Тексты")
            self.assertEqual(self.buttons(texts)[-1].callback_data, "rdy:month:sound:202701.0")
            intro = await click(texts, "📝 Текст опроса")
            edit = await click(intro, "✏️ Изменить")
            intro = await click(edit, "⬅️ Назад")
            texts = await click(intro, "⬅️ К текстам")
            phrases = await click(texts, "🔤 Фразы")
            phrase = await click(phrases, "🔤 📣 Ещё не заняты дни")
            edit = await click(phrase, "✏️ Изменить")
            self.assertIn("{days}", self.text(edit))
            phrase = await click(edit, "⬅️ Назад")
            phrases = await click(phrase, "⬅️ К фразам")
            texts = await click(phrases, "⬅️ К текстам")
            self.assertEqual(self.buttons(texts)[-1].callback_data, "rdy:month:sound:202701.0")
            for kind in ("pub", "pubupd"):
                preview = await self.press(f"rdy:tplprev:sound:{kind}~202701.0", 2001)
                self.assertIn("январь 2027", self.text(preview).split("────")[-1])
                self.assertNotIn("декабрь", self.text(preview))
                self.assertEqual(self.buttons(preview)[-1].callback_data, f"rdy:tpl:sound:{kind}~202701.0")
            poll = await self.press("rdy:texts:sound", 2001)
            self.assertEqual(self.buttons(poll)[-1].callback_data, "rdy:open:sound")
            denied = await self.press("rdy:texts:sound:~202701.0", 9999)
            self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])

        asyncio.run(run())

    def test_graph_help_works_without_plan_and_preserves_page(self):
        async def run():
            main = await self.press("rdy:month:sound", 2001)
            help_button = next(b for b in self.buttons(main) if b.text == "❓ Справка")
            self.assertEqual(help_button.callback_data, "rdy:graphhelp:sound:202611.0")
            help_screen = await self.press(help_button.callback_data, 2001)
            for name in ("Изменить", "Замены", "Yandex", "Тексты", "Опрос", "Авто", "Сводка"):
                self.assertIn(name, self.text(help_screen))
            self.assertEqual(self.buttons(help_screen)[0].callback_data, "rdy:month:sound:202611.0")
            back = await self.press(self.buttons(help_screen)[0].callback_data, 2001)
            self.assertIn("График", self.text(back))
            denied = await self.press(help_button.callback_data, 9999)
            self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])

            names = [f"Участник {index:03d} " + "И" * 25 for index in range(120)]
            self.plan({"2026-11-15": {"Микшер": names}})
            page = await self.press("rdy:month:sound:1", 2001)
            self.assertIn("Страница 2/", self.text(page))
            texts_button = next(b for b in self.buttons(page) if b.text == "📝 Тексты")
            texts = await self.press(texts_button.callback_data, 2001)
            self.assertEqual(self.buttons(texts)[-1].callback_data, "rdy:month:sound:202611.1")
            page = await self.press(self.buttons(texts)[-1].callback_data, 2001)
            help_button = next(b for b in self.buttons(page) if b.text == "❓ Справка")
            help_screen = await self.press(help_button.callback_data, 2001)
            back_data = self.buttons(help_screen)[0].callback_data
            self.assertEqual(back_data, "rdy:month:sound:202611.1")
            back = await self.press(back_data, 2001)
            self.assertIn("Страница 2/", self.text(back))

        asyncio.run(run())

    def test_day_help_explains_actions_and_returns_to_selected_date(self):
        slots = {
            "2026-11-15": {"Микшер": ["Анна"]},
            "2026-11-22": {"Микшер": ["Борис"]},
        }
        self.plan(slots)

        async def run():
            dates = await self.press("rdy:pedit:sound:202611", 2001)
            day_button = [
                b for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ][1]
            day = await self.press(day_button.callback_data, 2001)
            self.assertIn("«Удалить» либо «Добавить»", self.text(day))
            rows = day.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual([b.text for b in rows[-1]], ["⬅️ К датам", "❓ Справка"])
            help_button = rows[-1][1]
            help_screen = await self.press(help_button.callback_data, 2001)
            for text in ("22.11", "название задачи", "У каждого назначения свой номер",
                         "Добавить", "утверждения"):
                self.assertIn(text, self.text(help_screen))
            back_button = self.buttons(help_screen)[0]
            self.assertEqual(back_button.callback_data, day_button.callback_data)
            back = await self.press(back_button.callback_data, 2001)
            self.assertIn("Борис", self.text(back))
            denied = await self.press(help_button.callback_data, 9999)
            self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])

            changed = {"2026-11-15": {"Микшер": []}, "2026-11-22": {"Микшер": []}}
            self.registry.set_schedule_slots(1001, "sound", "2026-11", changed)
            stale = await self.press(help_button.callback_data, 2001)
            self.assertIn("График изменился", self.text(stale))

        asyncio.run(run())

    def test_overview_missing_draft_and_empty_approved(self):
        self.assertIn("пока нет", self.overview())
        self.plan({"2026-11-15": {"Микшер": ["Черновой человек"]}}, approved=False)
        text = self.overview()
        self.assertIn("Не утверждён", text)
        self.assertIn("Напоминания по этому графику не отправляются", text)
        self.assertIn("Черновой человек", text)
        self.plan({})
        text = self.overview()
        self.assertIn("Утверждённый", text)
        self.assertIn("назначений нет", text)
        self.assertNotIn("Не утверждён", text)

    def test_member_month_assignments_use_approved_replacements_and_history(self):
        self.registry.add_service_task(1001, "sound", "Микшер")
        for name, user_id in (("Алексей", 3001), ("Мария", 3002)):
            self.registry.set_responsible_contact(1001, "sound", "Микшер", name, user_id)
        tasks = [{"name": "Микшер", "needed": 1}]
        self.plan({"2026-10-04": {"Микшер": ["Мария"]}}, month="2026-10", tasks=tasks)
        self.plan({
            "2026-11-15": {"Микшер": ["Алексей"]},
            "2026-11-22": {"Микшер": []},
        }, tasks=tasks)
        self.registry.set_replacement(
            "sound", "2026-11-15", "Микшер", "Алексей", "Мария", 3002, "", "admin", 1001,
        )
        self.registry.set_schedule_slots(
            1001, "sound", "2026-11", {
                "2026-11-15": {"Микшер": []},
                "2026-11-22": {"Микшер": ["Алексей"]},
            },
        )
        people = self.registry.readiness_people("sound")
        selected, dates, previous = schedule_plan.member_month_assignments(
            self.registry, "sound", date(2026, 11, 1), people,
        )
        self.assertIsNotNone(selected["approved"])
        self.assertEqual(dates.get("Мария"), {date(2026, 11, 15)})
        self.assertNotIn("Алексей", dates)
        self.assertEqual(previous.get("Мария"), date(2026, 10, 4))

    def test_member_history_does_not_restore_replaced_person_from_snapshot(self):
        self.registry.add_service_task(1001, "sound", "Микшер")
        for name, user_id in (("Алексей", 3001), ("Мария", 3002)):
            self.registry.set_responsible_contact(1001, "sound", "Микшер", name, user_id)
        tasks = [{"name": "Микшер", "needed": 1}]
        self.plan({"2026-10-04": {"Микшер": ["Алексей"]}}, month="2026-10", tasks=tasks)
        self.registry.set_replacement(
            "sound", "2026-10-04", "Микшер", "Алексей", "Мария", 3002, "", "admin", 1001,
        )
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=["2026-11-15"],
            tasks=tasks, slots={"2026-11-15": {"Микшер": []}},
            last_served={"Алексей": "2026-10-04"},
        )
        _, _, previous = schedule_plan.member_month_assignments(
            self.registry, "sound", date(2026, 11, 1),
            self.registry.readiness_people("sound"),
        )
        self.assertNotIn("Алексей", previous)
        self.assertEqual(previous["Мария"], date(2026, 10, 4))

    def prepare_transfer(self, conflict=False):
        for uid, name in enumerate(("Аня", "Оля", "Мария"), 501):
            self.registry.bind_service_member(1001, "sound", name, uid, tasks=["звук"])
        self.plan({"2026-11-15": {"звук": ["Аня"]}}, tasks=self.registry.plan_tasks("sound"))
        self.registry.set_replacement(
            "sound", "2026-11-15", "звук", "Аня", "Оля", 502, "", "admin", 1001,
        )
        if conflict:
            self.registry.set_schedule_slots(
                1001, "sound", "2026-11", {"2026-11-15": {"звук": ["Мария"]}},
            )

    async def transfer_button(self, callback, label):
        button = next(b for b in self.buttons(callback) if b.text.endswith(label))
        return await self.press(button.callback_data)

    def test_replace_week_opens_unapproved_draft(self):
        self.prepare_transfer(conflict=True)
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        self.context.load_upcoming_service_events.return_value = plan_events(
            plan, self.registry.readiness_people("sound"),
        )

        async def run():
            dates = await self.press("service:service_replace:sound")
            week = await self.transfer_button(dates, "15.11")
            self.assertIn("Есть неутверждённые правки", self.text(week))
            draft = await self.transfer_button(week, "Открыть черновик")
            self.assertIn("Текущий Черновик отличается", self.text(draft))
            self.assertTrue(any("Перенести замены" in b.text for b in self.buttons(draft)))

        asyncio.run(run())

    def test_replacement_view_keeps_published_owner_after_qualification_and_departure(self):
        day = "2026-11-15"
        slots = {day: {"звук": ["Анна"]}}
        self.registry.bind_service_member(1001, "sound", "Анна", 5005, tasks=["звук"])
        self.plan(slots, approved=False, tasks=[{"name": "звук", "needed": 1, "max": 1}])
        # A previously one-off participant qualified before the new approval.
        # Only the published snapshot still identifies the original account.
        published = {"slots": slots, "days": {}, "approved_one_off": [{
            "sunday": day, "date": day, "task": "звук", "key": "Анна", "name": "Анна", "telegram_id": 5005,
        }]}
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", slots, chat_id=-10055, message_id=15,
            baseline={"slots": slots, "days": {}, "last_telegram": published},
        )
        self.registry.remove_service_member(1001, "sound", "Анна")
        self.registry.bind_service_member(1001, "sound", "Анна", 5007, tasks=["звук"])
        self.registry.set_service_member_short_name(1001, "sound", "Анна", "Аня")
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertEqual(plan["approved_one_off"], [])
        self.context.load_upcoming_service_events.return_value = plan_events(
            plan, self.registry.readiness_people("sound"),
        )

        async def run():
            dates = await self.press("service:service_replace:sound")
            week = await self.transfer_button(dates, "15.11")
            self.assertIn("  • Анна\n", self.text(week))
            self.assertNotIn("tg://user?id=5007", self.text(week))
            self.assertNotIn("Аня", self.text(week))

        asyncio.run(run())

    def test_replacement_view_does_not_attach_reapproved_contacts_to_old_events(self):
        def assign(account):
            self.registry.bind_service_member(1001, "sound", "Анна", account, tasks=["звук"])
            self.plan({"2026-11-15": {"звук": ["Анна"]}}, tasks=[{"name": "звук", "needed": 1}])

        assign(5005)
        self.context.load_upcoming_service_events.return_value = plan_events(
            self.registry.get_schedule_plan("sound", "2026-11"), self.registry.readiness_people("sound"),
        )

        async def run():
            dates = await self.press("service:service_replace:sound")
            assign(5007)
            week = await self.transfer_button(dates, "15.11")
            self.assertIn("  • Анна\n", self.text(week))
            self.assertNotIn("tg://user?id=5007", self.text(week))

        asyncio.run(run())

    def test_replacement_window_uses_publication_dates_and_keeps_short_button(self):
        day = "2026-11-15"
        self.registry.bind_service_member(1001, "sound", "Анна", 501, tasks=["звук"])
        self.plan({day: {"звук": ["Анна"]}}, tasks=[
            {"name": "звук", "needed": 1, "max": 1, "window": [-1, 1], "default_day": -1},
        ])
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        self.context.load_upcoming_service_events.return_value = plan_events(
            plan, self.registry.readiness_people("sound"),
        )

        async def run():
            dates = await self.press("service:service_replace:sound")
            week = await self.transfer_button(dates, "14.11–16.11")
            self.assertIn("▶️ 14.11 (сб) – 16.11 (пн)", self.text(week))

        asyncio.run(run())

    def test_replacement_and_edit_share_labels_empty_slots_and_current_contacts(self):
        day = "2026-11-15"
        self.registry.bind_service_member(1001, "sound", "Анна Полная", 501, tasks=["звук"])
        self.registry.set_service_member_short_name(1001, "sound", "Анна Полная", "Аня")
        self.registry.set_service_task_schedule_label(1001, "sound", "сборка", True)
        self.registry.set_readiness_phrase(1001, "sound", "empty", "Не занято")
        self.plan({
            day: {"звук": ["Анна Полная"], "сборка": []},
            "2026-11-22": {"звук": [], "сборка": []},
        }, tasks=[
            {"name": "звук", "needed": 1, "max": 1},
            {"name": "сборка", "needed": 1, "max": 1},
        ])
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        self.context.load_upcoming_service_events.return_value = plan_events(
            plan, self.registry.readiness_people("sound"),
        )

        async def run():
            dates = await self.press("service:service_replace:sound")
            week = await self.transfer_button(dates, "15.11")
            self.assertFalse(any("22.11" in button.text for button in self.buttons(dates)))
            self.assertIn("🗓 22.11\n  Не занято\n  🧰 сборка: Не занято", self.text(week))
            edit = await self.press("rdy:pedit:sound:202611")
            detail = await self.transfer_button(edit, "15.11")
            for screen in week, detail:
                body = self.text(screen)
                self.assertEqual(body.count('  • <a href="tg://user?id=501">Аня</a>'), 1)
                self.assertNotIn("🎚️ звук", body)
                self.assertIn("  🧰 сборка: Не занято", body)
            items = [b.text for b in self.buttons(week) if ":item:" in b.callback_data]
            self.assertEqual(items, ["🎚️ звук · вс 15.11"])
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11"), plan)

        asyncio.run(run())

    def test_transfer_reloads_dates_when_task_disabled_after_opening_replacements(self):
        day = "2026-11-15"
        self.plan({day: {"звук": ["Анна"], "сборка": ["Борис"]}},
                  tasks=schedule_plan.plan_tasks(self.registry, "sound"))
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        self.context.load_upcoming_service_events.return_value = plan_events(plan, [])

        async def run():
            dates = await self.press("service:service_replace:sound")
            self.registry.set_service_task_enabled(1001, "sound", "звук", False)
            updated = await self.transfer_button(dates, "15.11")
            self.assertIn("Состав задач изменился", self.text(updated))
            week = await self.transfer_button(updated, "15.11")
            self.assertIn("Борис", self.text(week))
            self.assertNotIn("Анна", self.text(week))
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11"), plan)

        asyncio.run(run())

    def test_replacements_hide_disabled_assignments_and_keep_button_indices(self):
        day = "2026-11-15"
        self.plan({
            day: {"звук": ["Анна"], "сборка": ["Борис"]},
            "2026-11-22": {"звук": ["Виктор"], "сборка": []},
        }, tasks=schedule_plan.plan_tasks(self.registry, "sound"))
        self.registry.set_service_task_enabled(1001, "sound", "звук", False)
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        self.context.load_upcoming_service_events.return_value = plan_events(plan, [])

        async def run():
            dates = await self.press("service:service_replace:sound")
            self.assertFalse(any("22.11" in button.text for button in self.buttons(dates)))
            week = await self.transfer_button(dates, "15.11")
            self.assertIn("Борис", self.text(week))
            for name in ("Анна", "Виктор"):
                self.assertNotIn(name, self.text(week))
            items = [b for b in self.buttons(week) if ":item:" in b.callback_data]
            self.assertEqual(len(items), 1)
            self.assertTrue(items[0].text.endswith("🧰 сборка · вс 15.11"))
            candidates = await self.press(items[0].callback_data)
            self.assertIn("Вместо: Борис", self.text(candidates))

        asyncio.run(run())

    def test_custom_task_order_with_empty_slots_matches_publication(self):
        day = "2026-11-15"
        slots = {"Микшер": ["Анна"], "Запись": [], "Камера": ["Борис"]}
        for task in slots:
            self.registry.add_service_task(1001, "sound", task)
            self.registry.set_service_task_schedule_label(1001, "sound", task, True)
        self.plan({day: slots}, tasks=[{"name": name, "needed": 1} for name in slots])
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        self.context.load_upcoming_service_events.return_value = plan_events(plan, [])

        async def run():
            dates = await self.press("service:service_replace:sound")
            week = await self.transfer_button(dates, "15.11")
            _, assignments = schedule_plan.max_schedule_version(self.registry, plan, [])
            for view in (
                self.overview(), self.text(week),
                schedule_plan.max_assignment_body("sound", assignments, {}),
                schedule_plan.approved_publication_preview(self.registry, self.registry.get_service("sound"), plan),
            ):
                with self.subTest(view=view):
                    self.assertLess(view.index("Микшер"), view.index("Запись"))
                    self.assertLess(view.index("Запись"), view.index("Камера"))

        asyncio.run(run())

    def test_replace_monday_opens_draft_for_previous_source_month(self):
        for uid, name in enumerate(("Аня", "Оля", "Мария"), 501):
            self.registry.bind_service_member(1001, "sound", name, uid, tasks=["звук"])
        self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=["2026-11-29"],
            tasks=self.registry.plan_tasks("sound"),
            slots={"2026-11-29": {"звук": ["Аня"]}}, days={"2026-11-29": {"Аня": 1}},
        )
        self.registry.set_replacement(
            "sound", "2026-11-30", "звук", "Аня", "Оля", 502, "", "admin", 1001,
        )
        self.registry.set_schedule_slots(
            1001, "sound", "2026-11", {"2026-11-29": {"звук": ["Мария"]}},
        )
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        self.context.load_upcoming_service_events.return_value = plan_events(
            plan, self.registry.readiness_people("sound"),
        )

        async def run():
            dates = await self.press("service:service_replace:sound")
            week = await self.transfer_button(dates, "30.11")
            self.assertIn("rdy:pedit:sound:202611", [b.callback_data for b in self.buttons(week)])

        asyncio.run(run())

    def test_day_transfer_is_first_and_returns_to_date_without_publishing(self):
        self.prepare_transfer()

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            detail = await self.transfer_button(dates, "15.11")
            self.assertTrue(self.text(detail).endswith("от актуального Графика с выполненными заменами."))
            label = "Перенести замены за 15.11"
            self.assertTrue(self.buttons(detail)[0].text.endswith(label))
            result = await self.transfer_button(detail, label)
            self.assertIn("Изменить › 15.11", self.text(result))
            self.assertIn("перенесены", self.text(result))
            self.assertNotIn("отличается", self.text(result))
            self.assertFalse(any(b.text.endswith(label) for b in self.buttons(result)))
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"]["2026-11-15"]["звук"], ["Оля"])
            self.assertEqual(plan["approved"]["2026-11-15"]["звук"], ["Аня"])
            self.context.bot.send_message.assert_not_awaited()

        asyncio.run(run())

    def test_long_day_transfer_warning_stays_with_keyboard(self):
        self.prepare_transfer()

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            with patch("bot.handlers.schedule_plan.plan_day_lines",
                       return_value=["Участник графика"] * 80):
                detail = await self.transfer_button(dates, "15.11")
            messages = detail.message.answer.await_args_list
            self.assertGreater(len(messages), 1)
            self.assertIn("🔁 Текущий Черновик отличается", messages[-1].args[0])
            self.assertTrue(self.buttons(detail)[0].text.endswith("Перенести замены за 15.11"))

        asyncio.run(run())

    def test_day_transfer_conflict_back_preserves_draft_and_scope(self):
        self.prepare_transfer(conflict=True)

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            detail = await self.transfer_button(dates, "15.11")
            choice = await self.transfer_button(detail, "Перенести замены за 15.11")
            back = await self.transfer_button(choice, "Назад")
            self.assertIn("Изменить › 15.11", self.text(back))
            self.assertIn("Мария", self.text(back))
            again = await self.transfer_button(back, "Перенести замены за 15.11")
            result = await self.transfer_button(again, "Взять замену")
            self.assertIn("перенесены", self.text(result))
            self.assertIn("Оля", self.text(result))

        asyncio.run(run())

    def test_transfer_button_changes_only_working_copy_and_rejects_replay(self):
        self.prepare_transfer()

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            self.assertTrue(self.text(dates).endswith("от актуального Графика с выполненными заменами."))
            label = "Перенести замены в черновик"
            result = await self.transfer_button(dates, label)
            self.assertIn("перенесены", self.text(result))
            self.assertFalse(any(b.text.endswith(label) for b in self.buttons(result)))
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"]["2026-11-15"]["звук"], ["Оля"])
            self.assertEqual(plan["approved"]["2026-11-15"]["звук"], ["Аня"])
            stale = await self.transfer_button(dates, label)
            self.assertIn("устарел", str(stale.answer.await_args))
            self.context.bot.send_message.assert_not_awaited()

        asyncio.run(run())

    def test_transfer_ignores_text_and_back_cancels_the_choice(self):
        self.prepare_transfer(conflict=True)
        handle_text = next(
            item.callback for item in self.router.message.handlers
            if item.callback.__name__ == "on_service_parameter"
        )

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            await handle_text(self.message(text="1"))
            conflict = await self.transfer_button(dates, "Перенести замены в черновик")
            back = await self.transfer_button(conflict, "Назад")
            stale = await self.transfer_button(conflict, "Взять замену")
            self.assertIn("устарел", str(stale.answer.await_args))
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"]["2026-11-15"]["звук"], ["Мария"])
            conflict = await self.transfer_button(back, "Перенести замены в черновик")
            await handle_text(self.message(text="Оля"))
            result = await self.transfer_button(conflict, "Взять замену")
            self.assertIn("перенесены", self.text(result))
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"]["2026-11-15"]["звук"], ["Оля"])
            self.assertEqual(plan["approved"]["2026-11-15"]["звук"], ["Аня"])

        asyncio.run(run())

    def test_transfer_distinguishes_save_failure_from_refresh_failure(self):
        self.prepare_transfer()

        async def run():
            label = "Перенести замены в черновик"
            dates = await self.press("rdy:pedit:sound:202611")
            with patch.object(self.registry, "transfer_draft_replacements",
                              side_effect=sqlite3.OperationalError("write failed")):
                failed = await self.transfer_button(dates, label)
            self.assertIn("Не удалось выполнить действие", self.text(failed))
            self.assertNotIn("Замены перенесены", self.text(failed))
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"]["2026-11-15"]["звук"], ["Аня"])

            dates = await self.press("rdy:pedit:sound:202611")
            original = self.registry.readiness_people

            def read(*args, **kwargs):
                if kwargs.get("connection") is None:
                    raise sqlite3.OperationalError("refresh failed")
                return original(*args, **kwargs)

            with patch.object(self.registry, "readiness_people", side_effect=read):
                saved = await self.transfer_button(dates, label)
            self.assertIn("Замены перенесены в черновик", self.text(saved))
            self.assertIn("не удалось обновить экран", self.text(saved))
            self.assertNotIn("Не удалось выполнить действие", self.text(saved))
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"]["2026-11-15"]["звук"], ["Оля"])
            self.assertEqual(plan["approved"]["2026-11-15"]["звук"], ["Аня"])

        asyncio.run(run())

    def test_edit_with_replacements_renders_fallback_on_send_failure(self):
        self.prepare_transfer()

        async def run():
            await self.press("rdy:month:sound:0", response_id=601)
            message = self.message()
            message.message_id = 601
            message.answer.side_effect = [RuntimeError("offline"), SimpleNamespace(message_id=602)]
            with patch.object(self, "message", return_value=message):
                result = await self.press("rdy:pedit:sound:202611", source_id=601)
            self.assertIn("Не удалось выполнить действие", self.text(result))
            self.assertEqual(message.answer.await_count, 2)

        asyncio.run(run())

    def test_late_transfer_error_does_not_close_newer_editor(self):
        self.prepare_transfer(conflict=True)

        async def run():
            dates = await self.press("rdy:pedit:sound:202611", response_id=601)
            started, release = asyncio.Event(), asyncio.Event()

            async def fail_once(*args, **kwargs):
                if not started.is_set():
                    started.set()
                    await release.wait()
                    raise RuntimeError("offline")

            with patch("bot.handlers._answer_callback", side_effect=fail_once):
                old = asyncio.create_task(self.transfer_button(dates, "Перенести замены в черновик"))
                await asyncio.wait_for(started.wait(), timeout=2)
                newer = await self.press("rdy:pedit:sound:202611", response_id=602)
                release.set()
                stale = await old
            stale.message.answer.assert_not_awaited()
            conflict = await self.transfer_button(newer, "Перенести замены в черновик")
            self.assertIn("В черновике — Мария", self.text(conflict))

        asyncio.run(run())

    def test_transfer_refuses_button_from_another_screen(self):
        self.prepare_transfer()

        async def run():
            dates = await self.press("rdy:pedit:sound:202611", response_id=601)
            data = next(b.callback_data for b in self.buttons(dates) if ":pxfer:" in b.callback_data)
            stale = await self.press(data, source_id=602)
            self.assertIn("устарел", str(stale.answer.await_args))
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"]["2026-11-15"]["звук"], ["Аня"])
            result = await self.press(data, source_id=601)
            self.assertIn("перенесены", self.text(result))

        asyncio.run(run())

    def test_stale_day_back_cannot_cancel_newer_transfer(self):
        self.prepare_transfer(conflict=True)

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            detail = await self.transfer_button(dates, "15.11")
            choice = await self.transfer_button(detail, "Перенести замены за 15.11")
            back = next(b.callback_data for b in self.buttons(choice) if ":pdate:" in b.callback_data)
            current = await self.press("rdy:pedit:sound:202611", response_id=602)
            stale = await self.press(back, source_id=601)
            self.assertIn("устарел", str(stale.answer.await_args))
            result = await self.transfer_button(current, "Перенести замены в черновик")
            self.assertIn("В черновике", self.text(result))

        asyncio.run(run())

    def test_delayed_day_cannot_replace_newer_transfer_session(self):
        self.prepare_transfer()

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            lock = asyncio.Lock()
            await lock.acquire()
            with patch("bot.handlers.readiness.service_lock", return_value=lock):
                slow = asyncio.create_task(self.transfer_button(dates, "15.11"))
                await asyncio.sleep(0)
            try:
                newer = await self.press("rdy:pedit:sound:202611", response_id=602)
            finally:
                lock.release()
            old = await slow
            self.assertNotIn("Перенести замены", self.text(old))
            result = await self.transfer_button(newer, "Перенести замены в черновик")
            self.assertIn("перенесены", self.text(result))

        asyncio.run(run())

    def test_delayed_edit_cannot_replace_newer_transfer_session(self):
        self.prepare_transfer()

        async def run():
            lock = asyncio.Lock()
            await lock.acquire()
            with patch("bot.handlers.readiness.service_lock", return_value=lock):
                slow = asyncio.create_task(self.press("rdy:pedit:sound:202611"))
                await asyncio.sleep(0)
            try:
                newer = await self.press("rdy:pedit:sound:202611", response_id=602)
            finally:
                lock.release()
            old = await slow
            self.assertNotIn("Перенести замены", self.text(old))
            result = await self.transfer_button(newer, "Перенести замены в черновик")
            self.assertIn("перенесены", self.text(result))

        asyncio.run(run())

    def test_transfer_offers_conflict_and_respects_both_choices(self):
        self.prepare_transfer(conflict=True)
        for name in ("Мария", "Оля"):
            self.registry.set_service_member_short_name(1001, "sound", name, "М.")

        async def run():
            for choice, expected in (("Оставить черновик", "Мария"), ("Взять замену", "Оля")):
                dates = await self.press("rdy:pedit:sound:202611")
                conflict = await self.transfer_button(dates, "Перенести замены в черновик")
                self.assertIn("В черновике — Мария", self.text(conflict))
                self.assertIn("С заменой — Оля", self.text(conflict))
                await self.transfer_button(conflict, choice)
                plan = self.registry.get_schedule_plan("sound", "2026-11")
                self.assertEqual(plan["slots"]["2026-11-15"]["звук"], [expected])

        asyncio.run(run())

    def prepare_editor_owners(self):
        from bot import schedule_editor

        self.registry.bind_service_member(1001, "sound", "A", 111, tasks=["звук"])
        self.registry.bind_service_member(1001, "sound", "B", 112, tasks=["сборка"])
        self.plan(
            {"2026-11-15": {"звук": ["A"], "сборка": ["B"]}}, approved=False,
            tasks=schedule_plan.plan_tasks(self.registry, "sound"),
        )
        args = self.registry, 1001, "sound", "2026-11"
        version = schedule_editor.execute(*args, {"action": "load"})["version"]
        schedule_editor.execute(*args, {"action": "save", "version": version})

    async def open_editor_day_and_slot(self):
        dates = await self.press("rdy:pedit:sound:202611")
        day = await self.press(next(
            b.callback_data for b in self.buttons(dates) if b.callback_data.startswith("rdy:pdate:")
        ))
        slot = await self.press(next(
            b.callback_data for b in self.buttons(day)
            if b.callback_data.startswith("rdy:ptask:") and "звук" in b.text
        ))
        return day, slot

    def test_slot_rejects_rebound_candidate_after_render(self):
        self.prepare_editor_owners()
        self.registry.bind_service_member(1001, "sound", "C", 113, tasks=["звук"])

        async def run():
            _, slot = await self.open_editor_day_and_slot()
            callback = next(b.callback_data for b in self.buttons(slot)
                            if b.callback_data.startswith("rdy:padd:") and "C" in b.text)
            self.registry.bind_service_member(1001, "sound", "C", 515, tasks=["звук"])
            result = await self.press(callback)
            self.assertIn("Состав изменился", self.text(result))
            after = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(after["slots"]["2026-11-15"]["звук"], ["A"])

        asyncio.run(run())

    async def open_candidate_tasks(self, *, quick):
        self.prepare_editor_owners()
        self.registry.bind_service_member(1001, "sound", "C", 113, tasks=["звук"])
        day, _ = await self.open_editor_day_and_slot()
        add = next(b.callback_data for b in self.buttons(day) if b.callback_data.endswith(".add"))
        if quick:
            return await self.press(add)
        remove = await self.press(add.replace("rdy:pquick:", "rdy:pbulkinit:").removesuffix(".add"))
        return await self.press(next(b.callback_data for b in self.buttons(remove)
                                     if b.callback_data.startswith("rdy:pbulkkeep:")))

    async def enter_candidate_number(self):
        handler = next(item.callback for item in self.router.message.handlers
                       if item.callback.__name__ == "on_service_parameter")
        message = self.message(1001, "1")
        await handler(message)
        return SimpleNamespace(message=message)

    def test_quick_add_uses_account_from_the_displayed_candidate_list(self):
        async def run():
            tasks = await self.open_candidate_tasks(quick=True)
            self.registry.bind_service_member(1001, "sound", "C", 515, tasks=["звук"])
            candidates = await self.transfer_button(tasks, "звук")
            self.assertIn("1. C", self.text(candidates))
            await self.enter_candidate_number()
            after = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual([o["telegram_id"] for o in after["editor_owners"] if o["key"] == "C"], [515])

        asyncio.run(run())

    def test_bulk_add_resets_stale_selection_and_accepts_fresh_number(self):
        async def run():
            tasks = await self.open_candidate_tasks(quick=False)
            candidates = await self.transfer_button(tasks, "звук")
            self.assertIn("1. C", self.text(candidates))
            self.registry.bind_service_member(1001, "sound", "C", 515, tasks=["звук"])
            refreshed = await self.enter_candidate_number()
            self.assertIn("Список участников изменился", self.text(refreshed))
            self.assertNotIn("Выбраны номера", self.text(refreshed))
            selected = await self.enter_candidate_number()
            added = await self.transfer_button(selected, "Добавить выбранных")
            await self.transfer_button(added, "Сохранить")
            after = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual([o["telegram_id"] for o in after["editor_owners"] if o["key"] == "C"], [515])

        asyncio.run(run())

    def test_quick_add_cannot_use_another_lists_accounts_after_waiting(self):
        from contextlib import asynccontextmanager
        from bot import readiness

        async def run():
            tasks = await self.open_candidate_tasks(quick=True)
            candidates = await self.transfer_button(tasks, "звук")
            started, release = asyncio.Event(), asyncio.Event()

            @asynccontextmanager
            async def delay(service_id):
                started.set()
                await release.wait()
                yield

            with patch.object(readiness, "service_lock", delay):
                old = asyncio.create_task(self.enter_candidate_number())
                await asyncio.wait_for(started.wait(), timeout=2)
            self.registry.bind_service_member(1001, "sound", "C", 515, tasks=["звук"])
            tasks = await self.transfer_button(candidates, "Выбрать другую задачу")
            await self.transfer_button(tasks, "звук")
            release.set()
            self.assertIn("устарел", self.text(await old))
            after = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(after["slots"]["2026-11-15"]["звук"], ["A"])

        asyncio.run(run())

    def test_bulk_add_keeps_staged_account_when_issuing_another_list(self):
        async def run():
            tasks = await self.open_candidate_tasks(quick=False)
            await self.transfer_button(tasks, "звук")
            selected = await self.enter_candidate_number()
            self.registry.bind_service_member(1001, "sound", "C", 515, tasks=["звук"])
            added = await self.transfer_button(selected, "Добавить выбранных")
            result = await self.transfer_button(added, "Сохранить")
            self.assertIn("Состав изменился", self.text(result))
            after = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(after["slots"]["2026-11-15"]["звук"], ["A"])

        asyncio.run(run())

    def test_bulk_back_does_not_link_staged_assignment_to_rebound_account(self):
        async def run():
            tasks = await self.open_candidate_tasks(quick=False)
            await self.transfer_button(tasks, "звук")
            selected = await self.enter_candidate_number()
            added = await self.transfer_button(selected, "Добавить выбранных")
            self.registry.bind_service_member(1001, "sound", "C", 515, tasks=["звук"])
            self.registry.set_service_member_short_name(1001, "sound", "C", "Новое")
            tasks = await self.transfer_button(added, "Выбрать другую задачу")
            remove = await self.transfer_button(tasks, "К участникам дня")
            self.assertIn("2. C", self.text(remove))
            self.assertNotIn("tg://user?id=515", self.text(remove))
            self.assertNotIn("Новое", self.text(remove))
            self.assertIn("tg://user?id=111", self.text(remove))
            self.assertIn("tg://user?id=112", self.text(remove))

        asyncio.run(run())

    def test_bulk_rebound_name_requires_saving_removal_before_reassignment(self):
        self.prepare_editor_owners()
        self.registry.bind_service_member(1001, "sound", "A", 515, tasks=["звук"])

        async def run():
            day, _ = await self.open_editor_day_and_slot()
            add = next(b.callback_data for b in self.buttons(day) if b.callback_data.endswith(".add"))
            await self.press(add.replace("rdy:pquick:", "rdy:pbulkinit:").removesuffix(".add"))
            selected = await self.enter_candidate_number()
            tasks = await self.transfer_button(selected, "Удалить выбранных")
            await self.transfer_button(tasks, "звук")
            selected = await self.enter_candidate_number()
            blocked = await self.transfer_button(selected, "Добавить выбранных")
            self.assertIn("Сначала сохраните удаление", self.text(blocked))

            picker = await self.press(next(
                b.callback_data for b in self.buttons(blocked) if b.callback_data.startswith("rdy:pnew:")
            ))
            request = picker.message.answer.await_args.kwargs["reply_markup"].keyboard[0][0].request_users
            message = self.message(text=None)
            message.users_shared = SimpleNamespace(
                request_id=request.request_id,
                users=[SimpleNamespace(user_id=515, first_name="A", last_name="", username="")],
            )
            handler = next(item.callback for item in self.router.message.handlers
                           if item.callback.__name__ == "on_users_shared")
            await handler(message)
            blocked = SimpleNamespace(message=message)
            self.assertIn("Сначала сохраните удаление", self.text(blocked))
            before = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual([o["telegram_id"] for o in before["editor_owners"] if o["key"] == "A"], [111])

            await self.transfer_button(blocked, "Сохранить")
            _, slot = await self.open_editor_day_and_slot()
            await self.press(next(
                b.callback_data for b in self.buttons(slot) if b.callback_data.startswith("rdy:padd:")
            ))
            after = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual([o["telegram_id"] for o in after["editor_owners"] if o["key"] == "A"], [515])

        asyncio.run(run())

    def test_quick_add_rejects_rebound_candidate_after_render(self):
        async def run():
            tasks = await self.open_candidate_tasks(quick=True)
            add = await self.transfer_button(tasks, "звук")
            self.assertIn("1. C", self.text(add))
            self.registry.bind_service_member(1001, "sound", "C", 515, tasks=["звук"])
            result = await self.enter_candidate_number()
            self.assertIn("Состав изменился", self.text(result))
            after = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(after["slots"]["2026-11-15"]["звук"], ["A"])

        asyncio.run(run())

    def test_rebound_name_does_not_inherit_web_draft_links_or_short_name(self):
        self.prepare_editor_owners()
        self.registry.bind_service_member(1001, "sound", "A", 515, tasks=["звук"])
        self.registry.set_service_member_short_name(1001, "sound", "A", "Новое")
        self.registry.set_service_member_day(1001, "sound", "A", -1)
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        overview = month_overview(self.registry, 1001, "sound", self.now.date())
        self.assertNotIn("LINK:515:", overview)
        self.assertIn("• A", overview)
        summary = schedule_plan.plan_summary(self.registry, plan, None)
        text = schedule_plan.plan_text("Звук", plan, summary, self.now.tzinfo)
        self.assertIn("1 — A (без Telegram)", text)
        self.assertIn("0 — Новое", text)
        with patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.plan_png(self.registry, plan)
        self.assertNotIn("Новое", str(render.call_args.args[2]))

        async def run():
            day, slot = await self.open_editor_day_and_slot()
            self.assertIn("❌ A", [b.text for b in self.buttons(slot)])
            self.assertFalse(any(b.callback_data.startswith("rdy:pday:") for b in self.buttons(slot)))
            remove = await self.press(next(
                b.callback_data for b in self.buttons(day) if b.callback_data.endswith(".remove")
            ))
            for screen in (day, slot, remove):
                self.assertNotIn("tg://user?id=515", self.text(screen))
                self.assertNotIn("Новое", self.text(screen))
                self.assertNotIn("former:", self.text(screen))
                self.assertIn("A", self.text(screen))
            self.assertIn("tg://user?id=112", self.text(remove))
            self.assertIn("1. A", self.text(remove))
            handle_text = next(
                item.callback for item in self.router.message.handlers
                if item.callback.__name__ == "on_service_parameter"
            )
            await handle_text(self.message(text="1"))
            after = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(after["slots"]["2026-11-15"], {"звук": [], "сборка": ["B"]})
            self.assertEqual([o["telegram_id"] for o in after["editor_owners"]], [112])

        asyncio.run(run())

    def test_web_draft_day_picker_rechecks_owner_after_opening_slot(self):
        self.prepare_editor_owners()
        self.registry.set_service_member_day(1001, "sound", "A", -1)

        async def run():
            _, slot = await self.open_editor_day_and_slot()
            self.assertIn("tg://user?id=111", self.text(slot))
            callback = next(
                b.callback_data for b in self.buttons(slot) if b.callback_data.startswith("rdy:pday:")
            )
            self.registry.bind_service_member(1001, "sound", "A", 515, tasks=["звук"])
            picker = await self.press(callback)
            self.assertIn("A: в какой день", self.text(picker))
            self.assertNotIn("tg://user?id=515", self.text(picker))
            self.assertNotIn("former:", self.text(picker))

        asyncio.run(run())

    def test_web_draft_history_follows_owner_when_namesake_changes_key(self):
        self.prepare_editor_owners()
        with self.registry._connection() as db:
            self.registry._write_contact(db, 1001, "sound", "сборка", "A", 515, "")
            db.execute("""UPDATE schedule_plans SET last_served_json='{"A":"2026-10-18"}'
                          WHERE service_id='sound' AND month='2026-11'""")
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        summary = schedule_plan.plan_summary(self.registry, plan, None)
        text = schedule_plan.plan_text("Звук", plan, summary, self.now.tzinfo)
        overview = month_overview(self.registry, 1001, "sound", self.now.date(), include_load=True)
        for screen in (text, overview):
            self.assertIn("интервалы, нед.: 4", screen)
        shown = schedule_plan.draft_display(plan, summary.people)
        self.assertEqual(shown["last_served"], {"A · 111": "2026-10-18"})
        self.assertEqual(plan["last_served"], {"A": "2026-10-18"})
        self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11"), plan)
        from bot import schedule_editor
        args = self.registry, 1001, "sound", "2026-11"
        version = schedule_editor.execute(*args, {"action": "load"})["version"]
        schedule_editor.execute(*args, {"action": "save", "version": version})
        overview = month_overview(self.registry, 1001, "sound", self.now.date(), include_load=True)
        self.assertIn("интервалы, нед.: 4", overview)

    def test_removing_last_old_assignment_does_not_transfer_history_to_rebound_name(self):
        self.prepare_editor_owners()
        with self.registry._connection() as db:
            db.execute("""UPDATE schedule_plans SET last_served_json='{"A":"2026-10-18"}'
                          WHERE service_id='sound' AND month='2026-11'""")
        self.registry.bind_service_member(1001, "sound", "A", 515, tasks=["звук"])
        slots = self.registry.get_schedule_plan("sound", "2026-11")["slots"]
        slots["2026-11-15"]["звук"] = []
        self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        slots["2026-11-15"]["звук"] = ["A"]
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        self.assertNotIn("A", plan["last_served"])
        self.assertEqual(list(plan["last_served"].values()), ["2026-10-18"])
        slots["2026-11-15"]["звук"] = []
        self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        self.registry.bind_service_member(1001, "sound", "A", 111, tasks=["звук"])
        slots["2026-11-15"]["звук"] = ["A"]
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        people = self.registry.readiness_people("sound")
        self.assertEqual(schedule_plan.draft_display(plan, people)["last_served"], {"A": "2026-10-18"})
        from bot import schedule_editor
        loaded = schedule_editor.execute(self.registry, 1001, "sound", "2026-11", {"action": "load"})
        approved = self.registry.approve_schedule_without_publication(
            1001, "sound", "2026-11", expected_version=self.registry.schedule_plan_version(plan),
            expected_editor_version=loaded["version"], editor_warnings=loaded["warnings"],
        )
        self.assertEqual(approved["last_served"], {"A": "2026-10-18"})

    def test_web_draft_slot_preserves_owner_after_namesake_joins_and_removes_by_stored_key(self):
        self.prepare_editor_owners()
        with self.registry._connection() as db:
            self.registry._write_contact(db, 1001, "sound", "сборка", "A", 515, "")

        async def run():
            day, slot = await self.open_editor_day_and_slot()
            for screen in (day, slot):
                self.assertIn("tg://user?id=111", self.text(screen))
                self.assertNotIn("tg://user?id=515", self.text(screen))
            self.assertFalse(any(b.callback_data.startswith("rdy:padd:") for b in self.buttons(slot)))
            await self.press(next(
                b.callback_data for b in self.buttons(slot) if b.callback_data.startswith("rdy:prem:")
            ))
            after = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(after["slots"]["2026-11-15"], {"звук": [], "сборка": ["B"]})

        asyncio.run(run())

    def test_editing_approved_plan_saves_working_copy_immediately(self):
        from bot.excel_parser import RosterMember

        self.registry.sync_service_rosters({"sound": [
            RosterMember("Алексей", ("Микшер",)),
            RosterMember("Борис", ("Микшер",)),
        ]})
        self.registry.add_service_task(1001, "sound", "Микшер")
        slots = {"2026-11-15": {"Микшер": ["Алексей"]}}
        self.plan(slots, approved=True, tasks=[{"name": "Микшер", "needed": 1}])
        approved = self.registry.get_schedule_plan("sound", "2026-11")["approved"]

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                button.callback_data for button in self.buttons(dates)
                if button.callback_data.startswith("rdy:pdate:")
            ))
            task_list = await self.press(next(
                button.callback_data for button in self.buttons(day)
                if button.callback_data.startswith("rdy:pquick:")
                and button.callback_data.endswith(".add")
            ))
            add_stage = await self.press(next(
                button.callback_data for button in self.buttons(task_list)
                if button.callback_data.startswith("rdy:pbulktask:")
            ))
            self.assertIn("1. Борис", self.text(add_stage))
            input_handler = next(
                item.callback for item in self.router.message.handlers
                if item.callback.__name__ == "on_service_parameter"
            )
            saved = self.message(1001, "1")
            await input_handler(saved)
            current = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(current["slots"]["2026-11-15"]["Микшер"],
                             ["Алексей", "Борис"])
            self.assertEqual(current["approved"], approved)
            self.assertTrue(current["dirty"])
            self.assertNotIn("Микшер", saved.answer.await_args.args[0])
            self.assertIn("Борис", saved.answer.await_args.args[0])

        asyncio.run(run())

    def test_quick_add_allows_linked_duty_but_keeps_independent_tasks_exclusive(self):
        day = "2026-11-15"
        head, duty, other = "Микшер", "Запись", "Эфир"
        for task in (head, duty, other):
            self.registry.add_service_task(1001, "sound", task)
        for uid, name in enumerate(("Анна", "Борис", "Вера"), 3001):
            self.registry.bind_service_member(1001, "sound", name, uid, tasks=[head, duty, other])
        slots = {day: {head: ["Анна"], duty: [], other: ["Вера"]}}

        async def open_add(name):
            dates = await self.press("rdy:pedit:sound:202611")
            screen = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            tasks = await self.press(next(
                b.callback_data for b in self.buttons(screen)
                if b.callback_data.startswith("rdy:pquick:") and b.callback_data.endswith(".add")
            ))
            return await self.press(next(
                b.callback_data for b in self.buttons(tasks)
                if b.callback_data.startswith("rdy:pbulktask:") and name in b.text
            ))

        def handler(name):
            return next(item.callback for item in self.router.message.handlers
                        if item.callback.__name__ == name)

        async def run(mode, telegram):
            self.registry.set_task_dependency(1001, "sound", duty, [head], mode=mode)
            self.plan(slots, approved=False, tasks=self.registry.plan_tasks("sound"))
            independent = await open_add(other)
            self.assertNotIn("Анна", self.text(independent))
            self.assertNotIn("Вера", self.text(independent))
            self.assertIn("1. Борис", self.text(independent))
            candidates = await open_add(duty)
            self.assertIn("1. Анна", self.text(candidates))
            self.assertNotIn("Вера", self.text(candidates))
            self.assertEqual("2. Борис" in self.text(candidates), mode == "preferred")
            if telegram:
                picker = await self.press(next(
                    b.callback_data for b in self.buttons(candidates)
                    if b.callback_data.startswith("rdy:pnew:")
                ))
                request = picker.message.answer.await_args.kwargs[
                    "reply_markup"
                ].keyboard[0][0].request_users
                message = self.message(text=None)
                message.users_shared = SimpleNamespace(
                    request_id=request.request_id,
                    users=[SimpleNamespace(user_id=3001, first_name="Анна", last_name="", username="")],
                )
                await handler("on_users_shared")(message)
            else:
                await handler("on_service_parameter")(self.message(text="1"))
            saved = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(saved["slots"][day], {**slots[day], duty: ["Анна"]})

        for mode, telegram in [("required", False), ("required", True), ("preferred", False)]:
            with self.subTest(mode=mode, telegram=telegram):
                asyncio.run(run(mode, telegram))

    def test_slot_editor_separates_people_and_changes_only_selected_task_day(self):
        from bot.excel_parser import RosterMember

        self.registry.add_service_task(1001, "sound", "Микшер")
        self.registry.add_service_task(1001, "sound", "Запись")
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Анна", ("Микшер", "Запись")),
            RosterMember("Борис", ("Микшер",)),
            RosterMember("Виктор", ("Микшер",)),
            RosterMember("Дмитрий", ("Микшер",)),
            RosterMember("Елена", ("Запись",)),
            RosterMember("Занят", ("Запись",)),
        ]})
        self.registry.set_responsible_contact(1001, "sound", "Микшер", "Анна", 3001)
        self.registry.set_service_member_day(1001, "sound", "Анна", -4)
        self.registry.set_service_member_day(1001, "sound", "Борис", -3)
        day = "2026-11-15"
        slots = {day: {"Микшер": ["Анна", "Борис", "Виктор"],
                       "Запись": ["Анна", "Занят"]}}
        self.plan(slots, tasks=[
            {"name": "Микшер", "needed": 1, "max": 6, "day": -3},
            {"name": "Запись", "needed": 1, "max": 6},
        ])
        self.registry.set_schedule_day(1001, "sound", "2026-11", day, "Анна", -1)

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day_screen = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(day_screen)
                if b.callback_data.startswith("rdy:ptask:") and "Микшер" in b.text
            ))
            text = self.text(slot)
            self.assertIn("ЗВУК › График › Изменить › 46 нед. 09.11–15.11 › Микшер", text)
            self.assertIn('<a href="tg://user?id=3001">Анна</a> (сб 14.11)', text)
            labels = [b.text for b in self.buttons(slot)]
            self.assertTrue(any("Дмитрий" in label for label in labels))
            self.assertFalse(any("Елена" in label or "Занят" in label for label in labels))
            self.assertEqual(
                [b.text for b in self.buttons(slot) if b.callback_data.startswith("rdy:pday:")],
                ["📅 Анна (ср)"],
            )
            help_screen = await self.press(next(
                b.callback_data for b in self.buttons(slot)
                if b.callback_data.startswith("rdy:pslothelp:")
            ))
            self.assertIn("только этой задачи", self.text(help_screen))
            slot = await self.press(self.buttons(help_screen)[0].callback_data)
            other = await self.press(next(
                b.callback_data for b in self.buttons(slot)
                if b.callback_data.startswith("rdy:pslotother:")
            ))
            labels = [b.text for b in self.buttons(other)]
            self.assertTrue(any("Елена" in label for label in labels))
            self.assertFalse(any("Занят" in label or "Дмитрий" in label for label in labels))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(other)
                if b.callback_data.startswith("rdy:pslotmain:")
            ))
            pick_day = await self.press(next(
                b.callback_data for b in self.buttons(slot)
                if b.callback_data.startswith("rdy:pday:")
            ))
            self.assertIn("Другие задачи", self.text(pick_day))
            self.assertIn('<a href="tg://user?id=3001">Анна</a>', self.text(pick_day))
            self.assertIn("свой день участника или день служения", self.text(pick_day))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(pick_day)
                if b.callback_data.startswith("rdy:pdset:") and b.callback_data.endswith(".-2")
            ))
            self.assertIn('Анна</a> (пт 13.11)', self.text(slot))
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            person = next(p for p in self.registry.readiness_people("sound") if p["name"] == "Анна")
            self.assertEqual(schedule_plan.slot_offset(plan, person, day, "Микшер"), -2)
            self.assertEqual(schedule_plan.slot_offset(plan, person, day, "Запись"), -1)
            pick_day = await self.press(next(
                b.callback_data for b in self.buttons(slot)
                if b.callback_data.startswith("rdy:pday:")
            ))
            await self.press(next(
                b.callback_data for b in self.buttons(pick_day)
                if b.callback_data.startswith("rdy:pdset:") and b.callback_data.endswith(".n")
            ))
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(schedule_plan.slot_offset(plan, person, day, "Микшер"), -3)
            self.assertEqual(schedule_plan.slot_offset(plan, person, day, "Запись"), -1)
            slot = await self.press(next(
                b.callback_data for b in self.buttons(day_screen)
                if b.callback_data.startswith("rdy:ptask:") and "Микшер" in b.text
            ))
            # Кнопка прежней версии графика не открывает устаревшее назначение.
            self.assertIn("График изменился", self.text(slot))
            dates = await self.press("rdy:pedit:sound:202611")
            day_screen = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(day_screen)
                if b.callback_data.startswith("rdy:ptask:") and "Микшер" in b.text
            ))
            help_data = next(
                b.callback_data for b in self.buttons(slot)
                if b.callback_data.startswith("rdy:pslothelp:")
            )
            denied = await self.press(help_data, 9999)
            self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])
            other = await self.press(next(
                b.callback_data for b in self.buttons(slot)
                if b.callback_data.startswith("rdy:pslotother:")
            ))
            added = await self.press(next(
                b.callback_data for b in self.buttons(other)
                if b.callback_data.startswith("rdy:padd:") and "Елена" in b.text
            ))
            self.assertIn("не приписан", self.text(added))
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertIn("Елена", plan["slots"][day]["Микшер"])
            self.assertEqual(plan["approved"], slots)

        asyncio.run(run())

    def test_slot_editor_does_not_replace_newer_screen_after_async_load(self):
        self.plan(
            {"2026-11-15": {"Микшер": ["Анна"]}},
            tasks=[{"name": "Микшер", "needed": 1, "max": 1}],
        )

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            task = next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:ptask:")
            )
            started, release = asyncio.Event(), asyncio.Event()
            original = asyncio.to_thread

            async def delay(func, *args, **kwargs):
                if func is schedule_plan.plan_summary:
                    started.set()
                    await release.wait()
                return await original(func, *args, **kwargs)

            with patch("bot.handlers.asyncio.to_thread", side_effect=delay):
                old = asyncio.create_task(self.press(task))
                await asyncio.wait_for(started.wait(), timeout=2)
                newer = await self.press("rdy:pedit:sound:202611")
                release.set()
                stale = await old
            self.assertIn("Выберите дату", self.text(newer))
            stale.message.answer.assert_not_awaited()

        asyncio.run(run())

    def test_slot_callback_does_not_reopen_editor_after_cancel_during_load(self):
        from bot import readiness

        self.plan(
            {"2026-11-15": {"Микшер": ["Анна"]}},
            tasks=[{"name": "Микшер", "needed": 1, "max": 1}],
        )

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:ptask:")
            ))
            other = next(
                b.callback_data for b in self.buttons(slot)
                if b.callback_data.startswith("rdy:pslotother:")
            )
            started, release = asyncio.Event(), asyncio.Event()

            class DelayedLock:
                async def __aenter__(self):
                    started.set()
                    await release.wait()

                async def __aexit__(self, exc_type, exc, traceback):
                    return False

            cancel = next(
                item.callback for item in self.router.message.handlers
                if item.callback.__name__ == "on_cancel_service_command"
            )
            with patch.object(readiness, "service_lock", return_value=DelayedLock()):
                old = asyncio.create_task(self.press(other))
                await asyncio.wait_for(started.wait(), timeout=2)
                await cancel(self.message(text="/cancel"))
                release.set()
                stale = await old
            stale.message.answer.assert_not_awaited()
            self.assertIn("устарел", stale.answer.await_args.args[0])

        asyncio.run(run())

    def test_slot_changes_reject_cancel_while_waiting_for_mutation_lock(self):
        from bot import readiness

        self.registry.add_service_task(1001, "sound", "Микшер")
        self.registry.set_responsible_contact(
            1001, "sound", "Микшер", "Анна", 3001,
        )
        self.registry.set_service_member_day(1001, "sound", "Анна", -3)

        async def run():
            cancel = next(
                item.callback for item in self.router.message.handlers
                if item.callback.__name__ == "on_cancel_service_command"
            )
            for action in ("prem", "pclear", "pdset"):
                with self.subTest(action=action):
                    self.plan(
                        {"2026-11-15": {"Микшер": ["Анна"]}},
                        tasks=[{"name": "Микшер", "needed": 1, "max": 1}],
                    )
                    dates = await self.press("rdy:pedit:sound:202611")
                    day = await self.press(next(
                        b.callback_data for b in self.buttons(dates)
                        if b.callback_data.startswith("rdy:pdate:")
                    ))
                    slot = await self.press(next(
                        b.callback_data for b in self.buttons(day)
                        if b.callback_data.startswith("rdy:ptask:")
                    ))
                    if action == "pdset":
                        slot = await self.press(next(
                            b.callback_data for b in self.buttons(slot)
                            if b.callback_data.startswith("rdy:pday:")
                        ))
                        data = next(
                            b.callback_data for b in self.buttons(slot)
                            if b.callback_data.startswith("rdy:pdset:")
                            and b.callback_data.endswith(".-2")
                        )
                    else:
                        data = next(
                            b.callback_data for b in self.buttons(slot)
                            if b.callback_data.startswith(f"rdy:{action}:")
                        )
                    before = self.registry.get_schedule_plan("sound", "2026-11")
                    started, release = asyncio.Event(), asyncio.Event()
                    original_lock = readiness.service_lock
                    calls = 0

                    class DelayedLock:
                        async def __aenter__(self):
                            started.set()
                            await release.wait()

                        async def __aexit__(self, exc_type, exc, traceback):
                            return False

                    def delay_mutation_lock(service_id):
                        nonlocal calls
                        calls += 1
                        return DelayedLock() if calls == 2 else original_lock(service_id)

                    with patch.object(readiness, "service_lock", side_effect=delay_mutation_lock):
                        old = asyncio.create_task(self.press(data))
                        await asyncio.wait_for(started.wait(), timeout=2)
                        await cancel(self.message(text="/cancel"))
                        release.set()
                        stale = await old
                    self.assertIn("устарел", stale.answer.await_args.args[0])
                    stale.message.answer.assert_not_awaited()
                    after = self.registry.get_schedule_plan("sound", "2026-11")
                    self.assertEqual(after["slots"], before["slots"])
                    self.assertEqual(after["days"], before["days"])

        asyncio.run(run())

    def test_slot_add_rejects_cancel_during_summary(self):
        from bot.excel_parser import RosterMember

        self.registry.add_service_task(1001, "sound", "Микшер")
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Анна", ("Микшер",)),
        ]})
        self.plan(
            {"2026-11-15": {"Микшер": []}},
            tasks=[{"name": "Микшер", "needed": 1, "max": 1}],
        )

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:ptask:")
            ))
            add = next(
                b.callback_data for b in self.buttons(slot)
                if b.callback_data.startswith("rdy:padd:")
            )
            started, release = asyncio.Event(), asyncio.Event()
            original = asyncio.to_thread

            async def delay(func, *args, **kwargs):
                if func is schedule_plan.plan_summary:
                    started.set()
                    await release.wait()
                return await original(func, *args, **kwargs)

            cancel = next(
                item.callback for item in self.router.message.handlers
                if item.callback.__name__ == "on_cancel_service_command"
            )
            with patch("bot.handlers.asyncio.to_thread", side_effect=delay):
                old = asyncio.create_task(self.press(add))
                await asyncio.wait_for(started.wait(), timeout=2)
                await cancel(self.message(text="/cancel"))
                release.set()
                stale = await old
            self.assertIn("устарел", stale.answer.await_args.args[0])
            stale.message.answer.assert_not_awaited()
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"]["2026-11-15"]["Микшер"], [])

        asyncio.run(run())

    def test_required_duty_rejects_new_telegram_user_before_roster_registration(self):
        for task in ("Микшер", "Запись"):
            self.registry.add_service_task(1001, "sound", task)
        self.registry.set_task_dependency(1001, "sound", "Запись", ["Микшер"], mode="required")
        self.registry.bind_service_member(1001, "sound", "Борис", 3002, tasks=["Микшер", "Запись"])
        slots = {"2026-11-15": {"Микшер": ["Борис"], "Запись": []}}
        self.plan(slots, approved=False, tasks=self.registry.plan_tasks("sound"))

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:ptask:") and "Запись" in b.text
            ))
            picker = await self.press(next(
                b.callback_data for b in self.buttons(slot)
                if b.callback_data.startswith("rdy:pnew:")
            ))
            request = picker.message.answer.await_args.kwargs[
                "reply_markup"
            ].keyboard[0][0].request_users
            shared = self.message(text=None)
            shared.users_shared = SimpleNamespace(
                request_id=request.request_id,
                users=[SimpleNamespace(user_id=3001, first_name="Анна", last_name="", username="")],
            )
            handler = next(item.callback for item in self.router.message.handlers
                           if item.callback.__name__ == "on_users_shared")
            await handler(shared)
            self.assertIn("из участников смены", shared.answer.await_args.args[0])
            self.assertIsNone(self.registry.service_person("sound", 3001))
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11")["slots"], slots)

        asyncio.run(run())

    async def share_new_plan_user(self, screen, *, user_id=3001, name="Анна"):
        picker = await self.press(next(
            b.callback_data for b in self.buttons(screen)
            if b.callback_data.startswith("rdy:pnew:")
        ))
        request = picker.message.answer.await_args.kwargs[
            "reply_markup"
        ].keyboard[0][0].request_users
        shared = self.message(text=None)
        shared.users_shared = SimpleNamespace(
            request_id=request.request_id,
            users=[SimpleNamespace(user_id=user_id, first_name=name, last_name="", username="")],
        )
        handler = next(item.callback for item in self.router.message.handlers
                       if item.callback.__name__ == "on_users_shared")
        await handler(shared)
        return SimpleNamespace(message=shared)

    def test_slot_telegram_picker_uses_explicit_account_after_rebind(self):
        self.prepare_editor_owners()
        self.registry.bind_service_member(1001, "sound", "C", 113, tasks=["звук"])

        async def run():
            _, slot = await self.open_editor_day_and_slot()
            self.registry.bind_service_member(1001, "sound", "C", 515, tasks=["звук"])
            await self.share_new_plan_user(slot, user_id=515, name="C")
            after = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual([o["telegram_id"] for o in after["editor_owners"] if o["key"] == "C"], [515])

        asyncio.run(run())

    def test_bulk_telegram_picker_uses_explicit_account_after_rebind(self):
        async def run(quick):
            tasks = await self.open_candidate_tasks(quick=quick)
            candidates = await self.transfer_button(tasks, "звук")
            self.registry.bind_service_member(1001, "sound", "C", 515, tasks=["звук"])
            added = await self.share_new_plan_user(candidates, user_id=515, name="C")
            if not quick:
                await self.transfer_button(added, "Сохранить")
            after = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual([o["telegram_id"] for o in after["editor_owners"] if o["key"] == "C"], [515])

        for quick in (True, False):
            with self.subTest(quick=quick):
                asyncio.run(run(quick))

    def test_bulk_telegram_picker_keeps_other_staged_accounts(self):
        async def run():
            tasks = await self.open_candidate_tasks(quick=False)
            self.registry.bind_service_member(1001, "sound", "D", 114, tasks=["звук"])
            await self.transfer_button(tasks, "звук")
            selected = await self.enter_candidate_number()
            added = await self.transfer_button(selected, "Добавить выбранных")
            self.registry.bind_service_member(1001, "sound", "C", 515, tasks=["звук"])
            self.registry.bind_service_member(1001, "sound", "D", 516, tasks=["звук"])
            shared = await self.share_new_plan_user(added, user_id=516, name="D")
            result = await self.transfer_button(shared, "Сохранить")
            self.assertIn("Состав изменился", self.text(result))
            after = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(after["slots"]["2026-11-15"]["звук"], ["A"])

        asyncio.run(run())

    def test_bulk_telegram_picker_cannot_rebind_staged_anchor_through_duty(self):
        self.registry.add_service_task(1001, "sound", "Запись")
        self.registry.set_task_dependency(1001, "sound", "Запись", ["звук"], mode="required")

        async def run():
            tasks = await self.open_candidate_tasks(quick=False)
            self.registry.bind_service_member(1001, "sound", "C", 113, tasks=["звук", "Запись"])
            anchor = await self.transfer_button(tasks, "звук")
            added = await self.share_new_plan_user(anchor, user_id=113, name="C")
            tasks = await self.transfer_button(added, "Выбрать другую задачу")
            duty = await self.transfer_button(tasks, "Запись")
            self.registry.bind_service_member(1001, "sound", "C", 515, tasks=["звук", "Запись"])
            blocked = await self.share_new_plan_user(duty, user_id=515, name="C")
            self.assertIn("Состав изменился", self.text(blocked))
            result = await self.transfer_button(blocked, "Сохранить")
            self.assertIn("Состав изменился", self.text(result))
            after = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(after["slots"]["2026-11-15"]["звук"], ["A"])

        asyncio.run(run())

    def test_new_telegram_user_replacing_anchor_rolls_back_on_required_duty_error(self):
        for task in ("Микшер", "Запись"):
            self.registry.add_service_task(1001, "sound", task)
        self.registry.set_task_dependency(1001, "sound", "Запись", ["Микшер"], mode="required")
        self.registry.bind_service_member(1001, "sound", "Борис", 3002, tasks=["Микшер", "Запись"])
        slots = {"2026-11-15": {"Микшер": ["Борис"], "Запись": ["Борис"]}}
        self.plan(slots, approved=False, tasks=self.registry.plan_tasks("sound"))

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:ptask:") and "Микшер" in b.text
            ))
            failed = await self.share_new_plan_user(slot)
            self.assertIn("не входит в смену", self.text(failed))
            self.assertIsNone(self.registry.service_person("sound", 3001))
            self.assertIsNone(self.registry.get_responsible_contact("sound", "Микшер", "Анна"))
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11")["slots"], slots)

        asyncio.run(run())

    def test_saved_telegram_assignment_survives_summary_read_failure(self):
        self.registry.add_service_task(1001, "sound", "Микшер")
        self.plan(
            {"2026-11-15": {"Микшер": []}},
            tasks=[{"name": "Микшер", "needed": 1, "max": 1}],
        )

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:ptask:")
            ))
            original = schedule_plan.plan_summary

            def unavailable(*args, **kwargs):
                if self.registry.service_person("sound", 3001):
                    raise sqlite3.OperationalError("summary unavailable")
                return original(*args, **kwargs)

            with patch.object(schedule_plan, "plan_summary", side_effect=unavailable):
                result = await self.share_new_plan_user(slot)
            self.assertIn("✅ Поставлен(а): Анна", self.text(result))
            self.assertNotIn("Не удалось сохранить", self.text(result))
            self.assertEqual(self.registry.service_person("sound", 3001)["name"], "Анна")
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"]["2026-11-15"]["Микшер"], ["Анна"])

        asyncio.run(run())

    def test_slot_readback_failure_rolls_back_new_member_and_assignment(self):
        self.registry.add_service_task(1001, "sound", "Микшер")
        day = "2026-11-15"
        slots = {day: {"Микшер": []}}
        self.plan(slots, tasks=[{"name": "Микшер", "needed": 1, "max": 1}])
        member = dict(name="Анна", telegram_id=3001, username="", day=day, task="Микшер")
        with patch.object(self.registry, "get_schedule_plan", side_effect=sqlite3.OperationalError):
            with self.assertRaises(sqlite3.OperationalError):
                self.registry.set_schedule_slots(
                    1001, "sound", "2026-11", {day: {"Микшер": ["Анна"]}}, new_members=[member],
                )
        self.assertIsNone(self.registry.service_person("sound", 3001))
        self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11")["slots"], slots)

    def test_post_save_error_does_not_replace_newer_screen(self):
        self.registry.add_service_task(1001, "sound", "Микшер")
        self.plan(
            {"2026-11-15": {"Микшер": []}},
            tasks=[{"name": "Микшер", "needed": 1, "max": 1}],
        )

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:ptask:")
            ))
            original = asyncio.to_thread
            started, release = asyncio.Event(), asyncio.Event()

            async def delay(func, *args, **kwargs):
                if func is schedule_plan.plan_summary and not started.is_set() and self.registry.service_person("sound", 3001):
                    started.set()
                    await release.wait()
                    raise sqlite3.OperationalError("summary unavailable")
                return await original(func, *args, **kwargs)

            with patch("bot.handlers.asyncio.to_thread", side_effect=delay):
                old = asyncio.create_task(self.share_new_plan_user(slot))
                await asyncio.wait_for(started.wait(), timeout=2)
                newer = await self.press("rdy:pedit:sound:202611")
                release.set()
                stale = await old
            self.assertIn("Выберите дату", self.text(newer))
            stale.message.answer.assert_not_awaited()
            self.assertEqual(self.registry.service_person("sound", 3001)["name"], "Анна")

        asyncio.run(run())

    def test_quick_telegram_add_rolls_back_on_write_failure_and_can_retry(self):
        self.registry.add_service_task(1001, "sound", "Микшер")
        slots = {"2026-11-15": {"Микшер": []}}
        self.plan(slots, tasks=[{"name": "Микшер", "needed": 1, "max": 1}])

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            tasks = await self.press(next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:pquick:") and b.callback_data.endswith(".add")
            ))
            candidates = await self.press(next(
                b.callback_data for b in self.buttons(tasks)
                if b.callback_data.startswith("rdy:pbulktask:")
            ))
            with self.registry._connection() as db:
                db.execute(
                    "CREATE TRIGGER reject_slots BEFORE UPDATE OF slots_json ON schedule_plans "
                    "BEGIN SELECT RAISE(ABORT, 'test'); END"
                )
            failed = await self.share_new_plan_user(candidates)
            self.assertIn("Не удалось сохранить", self.text(failed))
            self.assertIsNone(self.registry.service_person("sound", 3001))
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11")["slots"], slots)
            with self.registry._connection() as db:
                db.execute("DROP TRIGGER reject_slots")
            original = self.registry.readiness_people

            def unavailable(*args, **kwargs):
                if self.registry.service_person("sound", 3001):
                    raise sqlite3.OperationalError("day unavailable")
                return original(*args, **kwargs)

            with patch.object(self.registry, "readiness_people", side_effect=unavailable):
                result = await self.share_new_plan_user(failed)
            self.assertIn("✅ Назначение сохранено", self.text(result))
            self.assertEqual(self.registry.service_person("sound", 3001)["name"], "Анна")
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"]["2026-11-15"]["Микшер"], ["Анна"])
            self.assertEqual(plan["approved"], slots)

        asyncio.run(run())

    def test_bulk_telegram_add_waits_for_save_and_rechecks_name(self):
        self.registry.add_service_task(1001, "sound", "Микшер")
        slots = {"2026-11-15": {"Микшер": []}}
        self.plan(slots, tasks=[{"name": "Микшер", "needed": 1, "max": 1}])

        def action(screen, prefix):
            return next(b.callback_data for b in self.buttons(screen)
                        if b.callback_data.startswith("rdy:" + prefix + ":"))

        async def stage():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(action(dates, "pdate"))
            quick = next(b.callback_data for b in self.buttons(day)
                         if b.callback_data.startswith("rdy:pquick:") and b.callback_data.endswith(".remove"))
            removal = await self.press(
                quick.replace("rdy:pquick:", "rdy:pbulkinit:").removesuffix(".remove")
            )
            tasks = await self.press(action(removal, "pbulkkeep"))
            candidates = await self.press(action(tasks, "pbulktask"))
            staged = await self.share_new_plan_user(candidates)
            self.assertIn("Добавлен(а): Анна", self.text(staged))
            self.assertIsNone(self.registry.service_person("sound", 3001))
            return action(staged, "pbulksave")

        async def run():
            await stage()
            cancel = next(item.callback for item in self.router.message.handlers
                          if item.callback.__name__ == "on_cancel_service_command")
            await cancel(self.message(text="/cancel"))
            self.assertIsNone(self.registry.service_person("sound", 3001))
            save = await stage()
            self.registry.bind_service_member(1001, "sound", "Анна", 3002, tasks=["Микшер"])
            await self.press(save)
            self.assertIsNone(self.registry.service_person("sound", 3001))
            self.assertEqual(self.registry.service_person("sound", 3002)["name"], "Анна")
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11")["slots"], slots)

        asyncio.run(run())

    async def stage_linked_plan_user(self, first, second, mode, *, team=()):
        for task in ("Микшер", "Запись"):
            self.registry.add_service_task(1001, "sound", task)
        self.registry.set_task_dependency(1001, "sound", "Запись", ["Микшер"], mode=mode)
        slots = {"2026-11-15": {"Микшер": list(team), "Запись": []}}
        self.plan(slots, approved=False, tasks=self.registry.plan_tasks("sound"))

        def action(screen, prefix, label=""):
            return next(b.callback_data for b in self.buttons(screen)
                        if b.callback_data.startswith(f"rdy:{prefix}:") and label in b.text)

        dates = await self.press("rdy:pedit:sound:202611")
        day = await self.press(action(dates, "pdate"))
        quick = next(b.callback_data for b in self.buttons(day)
                     if b.callback_data.startswith("rdy:pquick:") and b.callback_data.endswith(".remove"))
        removal = await self.press(quick.replace("rdy:pquick:", "rdy:pbulkinit:").removesuffix(".remove"))
        tasks = await self.press(action(removal, "pbulkkeep"))
        staged = await self.share_new_plan_user(await self.press(action(tasks, "pbulktask", first)))
        tasks = await self.press(action(staged, "pbulkback"))
        staged = await self.share_new_plan_user(await self.press(action(tasks, "pbulktask", second)))
        self.assertIn("Добавлен(а): Анна", self.text(staged))
        self.assertIsNone(self.registry.service_person("sound", 3001))
        self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11")["slots"], slots)
        return staged

    def test_bulk_new_member_saves_duty_then_anchor_together(self):
        async def run():
            staged = await self.stage_linked_plan_user("Запись", "Микшер", "preferred")
            await self.press(next(b.callback_data for b in self.buttons(staged)
                                  if b.callback_data.startswith("rdy:pbulksave:")))
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"]["2026-11-15"], {"Микшер": ["Анна"], "Запись": ["Анна"]})
            for task in ("Микшер", "Запись"):
                contact = self.registry.get_responsible_contact("sound", task, "Анна")
                self.assertEqual(contact["telegram_id"], 3001)

        asyncio.run(run())

    def test_bulk_new_member_rolls_back_both_contacts_when_save_fails(self):
        async def run():
            staged = await self.stage_linked_plan_user("Микшер", "Запись", "required")
            with self.registry._connection() as db:
                db.execute(
                    "CREATE TRIGGER reject_slots BEFORE UPDATE OF slots_json ON schedule_plans "
                    "WHEN (SELECT COUNT(*) FROM responsible_contacts "
                    "WHERE service_id='sound' AND telegram_id=3001) = 2 "
                    "BEGIN SELECT RAISE(ABORT, 'test'); END"
                )
            failed = await self.press(next(b.callback_data for b in self.buttons(staged)
                                           if b.callback_data.startswith("rdy:pbulksave:")))
            self.assertIn("Не удалось выполнить действие", failed.answer.await_args.args[0])
            self.assertIsNone(self.registry.service_person("sound", 3001))
            for task in ("Микшер", "Запись"):
                self.assertIsNone(self.registry.get_responsible_contact("sound", task, "Анна"))
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"]["2026-11-15"], {"Микшер": [], "Запись": []})

        asyncio.run(run())

    async def remove_staged_assignments(self, numbers):
        staged = await self.stage_linked_plan_user("Микшер", "Запись", "required", team=["Борис"])

        async def press(screen, action):
            return await self.press(next(b.callback_data for b in self.buttons(screen)
                                         if b.callback_data.startswith(f"rdy:{action}:")))

        removal = await press(await press(staged, "pbulkback"), "pbulkback")
        for line in ("1. Борис", "2. Анна", "3. Анна", "У каждого назначения свой номер"):
            self.assertIn(line, self.text(removal))
        handler = next(item.callback for item in self.router.message.handlers
                       if item.callback.__name__ == "on_service_parameter")
        selected = self.message(text=numbers)
        await handler(selected)
        tasks = await press(SimpleNamespace(message=selected), "pbulkdel")
        self.assertIsNone(self.registry.service_person("sound", 3001))
        await press(tasks, "pbulksave")
        return self.registry.get_schedule_plan("sound", "2026-11")["slots"]["2026-11-15"]

    def test_bulk_new_member_removed_from_both_tasks_is_not_registered(self):
        slots = asyncio.run(self.remove_staged_assignments("1, 2, 3"))
        self.assertIsNone(self.registry.service_person("sound", 3001))
        self.assertEqual(slots, {"Микшер": [], "Запись": []})

    def test_bulk_new_member_keeps_only_the_remaining_assignment_and_contact(self):
        slots = asyncio.run(self.remove_staged_assignments("3"))
        self.assertEqual(slots, {"Микшер": ["Борис", "Анна"], "Запись": []})
        contact = self.registry.get_responsible_contact("sound", "Микшер", "Анна")
        self.assertEqual(contact["telegram_id"], 3001)
        self.assertIsNone(self.registry.get_responsible_contact("sound", "Запись", "Анна"))

    def test_slot_shared_user_rejects_cancel_while_waiting_for_lock(self):
        from bot import readiness

        self.registry.add_service_task(1001, "sound", "Микшер")
        self.plan(
            {"2026-11-15": {"Микшер": []}},
            tasks=[{"name": "Микшер", "needed": 1, "max": 1}],
        )

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:ptask:")
            ))
            picker = await self.press(next(
                b.callback_data for b in self.buttons(slot)
                if b.callback_data.startswith("rdy:pnew:")
            ))
            request = picker.message.answer.await_args.kwargs[
                "reply_markup"
            ].keyboard[0][0].request_users
            shared = self.message(text=None)
            shared.users_shared = SimpleNamespace(
                request_id=request.request_id,
                users=[SimpleNamespace(
                    user_id=3001, first_name="Анна", last_name="", username="",
                )],
            )
            handler = next(
                item.callback for item in self.router.message.handlers
                if item.callback.__name__ == "on_users_shared"
            )
            cancel = next(
                item.callback for item in self.router.message.handlers
                if item.callback.__name__ == "on_cancel_service_command"
            )
            started, release = asyncio.Event(), asyncio.Event()

            class DelayedLock:
                async def __aenter__(self):
                    started.set()
                    await release.wait()

                async def __aexit__(self, exc_type, exc, traceback):
                    return False

            with patch.object(readiness, "service_lock", return_value=DelayedLock()):
                old = asyncio.create_task(handler(shared))
                await asyncio.wait_for(started.wait(), timeout=2)
                await cancel(self.message(text="/cancel"))
                release.set()
                await old
            self.assertIn("устарел", shared.answer.await_args.args[0])
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"]["2026-11-15"]["Микшер"], [])
            self.assertNotIn(
                "Анна", [p["name"] for p in self.registry.readiness_people("sound")]
            )

        asyncio.run(run())

    def test_slot_shared_user_rejects_cancel_during_summary(self):
        self.registry.add_service_task(1001, "sound", "Микшер")
        self.plan(
            {"2026-11-15": {"Микшер": []}},
            tasks=[{"name": "Микшер", "needed": 1, "max": 1}],
        )

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:ptask:")
            ))
            picker = await self.press(next(
                b.callback_data for b in self.buttons(slot)
                if b.callback_data.startswith("rdy:pnew:")
            ))
            request = picker.message.answer.await_args.kwargs[
                "reply_markup"
            ].keyboard[0][0].request_users
            shared = self.message(text=None)
            shared.users_shared = SimpleNamespace(
                request_id=request.request_id,
                users=[SimpleNamespace(
                    user_id=3001, first_name="Анна", last_name="", username="",
                )],
            )
            handler = next(
                item.callback for item in self.router.message.handlers
                if item.callback.__name__ == "on_users_shared"
            )
            cancel = next(
                item.callback for item in self.router.message.handlers
                if item.callback.__name__ == "on_cancel_service_command"
            )
            started, release = asyncio.Event(), asyncio.Event()
            original = asyncio.to_thread

            async def delay(func, *args, **kwargs):
                if func is schedule_plan.plan_summary:
                    started.set()
                    await release.wait()
                return await original(func, *args, **kwargs)

            with patch("bot.handlers.asyncio.to_thread", side_effect=delay):
                old = asyncio.create_task(handler(shared))
                await asyncio.wait_for(started.wait(), timeout=2)
                await cancel(self.message(text="/cancel"))
                release.set()
                await old
            self.assertIn("устарел", shared.answer.await_args.args[0])
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"]["2026-11-15"]["Микшер"], [])
            self.assertNotIn(
                "Анна", [p["name"] for p in self.registry.readiness_people("sound")]
            )

            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:ptask:")
            ))
            picker = await self.press(next(
                b.callback_data for b in self.buttons(slot)
                if b.callback_data.startswith("rdy:pnew:")
            ))
            request = picker.message.answer.await_args.kwargs[
                "reply_markup"
            ].keyboard[0][0].request_users
            shared.users_shared.request_id = request.request_id
            await handler(shared)
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"]["2026-11-15"]["Микшер"], ["Анна"])
            self.assertIn(
                "Анна", [p["name"] for p in self.registry.readiness_people("sound")]
            )

        asyncio.run(run())

    def test_bulk_delete_rejects_selection_not_shown_on_pressed_screen(self):
        self.registry.add_service_task(1001, "sound", "Микшер")
        self.plan(
            {"2026-11-15": {"Микшер": ["Анна", "Борис"]}},
            tasks=[{"name": "Микшер", "needed": 1, "max": 2}],
        )

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            quick = next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:pquick:") and b.callback_data.endswith(".remove")
            )
            await self.press(quick.replace("rdy:pquick:", "rdy:pbulkinit:").removesuffix(".remove"))
            input_handler = next(
                item.callback for item in self.router.message.handlers
                if item.callback.__name__ == "on_service_parameter"
            )
            first = self.message(text="1")
            sending, send_release = asyncio.Event(), asyncio.Event()
            started, release = asyncio.Event(), asyncio.Event()
            original = asyncio.to_thread

            async def delay_send(text, **kwargs):
                if "Выбраны номера: 1" in text:
                    sending.set()
                    await send_release.wait()
                return SimpleNamespace(message_id=4567)

            async def delay(func, *args, **kwargs):
                if func is schedule_plan.plan_summary:
                    started.set()
                    await release.wait()
                return await original(func, *args, **kwargs)

            first.answer.side_effect = delay_send
            pending_first = asyncio.create_task(input_handler(first))
            await asyncio.wait_for(sending.wait(), timeout=2)
            second = self.message(text="2")
            with patch("bot.handlers.asyncio.to_thread", side_effect=delay):
                pending_render = asyncio.create_task(input_handler(second))
                await asyncio.wait_for(started.wait(), timeout=2)
                send_release.set()
                await pending_first
                release.set()
                await pending_render
            second.answer.assert_not_awaited()
            old_delete = next(
                b.callback_data for b in self.buttons(SimpleNamespace(message=first))
                if b.callback_data.startswith("rdy:pbulkdel:")
            )
            stale = await self.press(old_delete)
            self.assertIn("устарел", stale.answer.await_args.args[0])
            stale.message.answer.assert_not_awaited()
            self.assertEqual(
                self.registry.get_schedule_plan("sound", "2026-11")["slots"]["2026-11-15"]["Микшер"],
                ["Анна", "Борис"],
            )
            retry = self.message(text="2")
            await input_handler(retry)
            self.assertIn("Выбраны номера: 2", retry.answer.await_args.args[0])
            current = next(
                b.callback_data for b in self.buttons(SimpleNamespace(message=retry))
                if b.callback_data.startswith("rdy:pbulkdel:")
            )
            task_list = await self.press(current)
            saved = await self.press(next(
                b.callback_data for b in self.buttons(task_list)
                if b.callback_data.startswith("rdy:pbulksave:")
            ))
            self.assertIn("Анна", self.text(saved))
            self.assertEqual(
                self.registry.get_schedule_plan("sound", "2026-11")["slots"]["2026-11-15"]["Микшер"],
                ["Анна"],
            )

        asyncio.run(run())

    def test_bulk_add_rejects_selection_from_an_older_screen(self):
        from bot import readiness
        from bot.excel_parser import RosterMember

        self.registry.add_service_task(1001, "sound", "Микшер")
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Анна", ("Микшер",)),
            RosterMember("Борис", ("Микшер",)),
        ]})
        self.plan(
            {"2026-11-15": {"Микшер": []}},
            tasks=[{"name": "Микшер", "needed": 1, "max": 2}],
        )

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            quick = next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:pquick:") and b.callback_data.endswith(".remove")
            )
            removal = await self.press(
                quick.replace("rdy:pquick:", "rdy:pbulkinit:").removesuffix(".remove")
            )
            tasks = await self.press(next(
                b.callback_data for b in self.buttons(removal)
                if b.callback_data.startswith("rdy:pbulkkeep:")
            ))
            candidates = await self.press(next(
                b.callback_data for b in self.buttons(tasks)
                if b.callback_data.startswith("rdy:pbulktask:")
            ))
            input_handler = next(
                item.callback for item in self.router.message.handlers
                if item.callback.__name__ == "on_service_parameter"
            )
            picker = next(
                b.callback_data for b in self.buttons(candidates)
                if b.callback_data.startswith("rdy:pnew:")
            )
            started, release = asyncio.Event(), asyncio.Event()
            original_lock = readiness.service_lock
            calls = 0

            class DelayedLock:
                async def __aenter__(self):
                    started.set()
                    await release.wait()

                async def __aexit__(self, exc_type, exc, traceback):
                    return False

            def delay_first_lock(service_id):
                nonlocal calls
                calls += 1
                return DelayedLock() if calls == 1 else original_lock(service_id)

            first = self.message(text="1")
            with patch.object(readiness, "service_lock", side_effect=delay_first_lock):
                pending_picker = asyncio.create_task(self.press(picker))
                await asyncio.wait_for(started.wait(), timeout=2)
                await input_handler(first)
                release.set()
                stale_picker = await pending_picker
            stale_picker.message.answer.assert_not_awaited()
            self.assertIn("устарел", stale_picker.answer.await_args.args[0])
            old_add = next(
                b.callback_data for b in self.buttons(SimpleNamespace(message=first))
                if b.callback_data.startswith("rdy:pbulkadd:")
            )
            second = self.message(text="2")
            await input_handler(second)
            stale = await self.press(old_add)
            self.assertIn("устарел", stale.answer.await_args.args[0])
            stale.message.answer.assert_not_awaited()
            added = await self.press(next(
                b.callback_data for b in self.buttons(SimpleNamespace(message=second))
                if b.callback_data.startswith("rdy:pbulkadd:")
            ))
            saved = await self.press(next(
                b.callback_data for b in self.buttons(added)
                if b.callback_data.startswith("rdy:pbulksave:")
            ))
            self.assertIn("Борис", self.text(saved))
            self.assertEqual(
                self.registry.get_schedule_plan("sound", "2026-11")["slots"]["2026-11-15"]["Микшер"],
                ["Борис"],
            )

        asyncio.run(run())

    def test_slot_editor_paginates_candidates_and_keeps_navigation(self):
        from bot.excel_parser import RosterMember

        self.registry.add_service_task(1001, "sound", "Микшер")
        self.registry.sync_service_rosters({"sound": [
            RosterMember(f"Участник {i}", ("Микшер",)) for i in range(12)
        ]})
        self.plan({"2026-11-15": {"Микшер": []}},
                  tasks=[{"name": "Микшер", "needed": 1, "max": 1}])

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:ptask:")
            ))
            self.assertIn("Страница 1/2", self.text(slot))
            buttons = self.buttons(slot)
            self.assertEqual(sum(b.callback_data.startswith("rdy:padd:") for b in buttons), 6)
            self.assertTrue(any(b.text == "❓ Справка" for b in buttons))
            first_candidate = next(b.callback_data for b in buttons if b.callback_data.startswith("rdy:padd:"))
            page = await self.press(next(
                b.callback_data for b in buttons if b.callback_data.startswith("rdy:pslotpage:")
            ))
            self.assertIn("Страница 2/2", self.text(page))
            self.assertTrue(any(b.text == "❓ Справка" for b in self.buttons(page)))
            stale = await self.press(first_candidate)
            self.assertIn("устарел", stale.answer.await_args.args[0].lower())
            help_screen = await self.press(next(
                b.callback_data for b in self.buttons(page)
                if b.callback_data.startswith("rdy:pslothelp:")
            ))
            page = await self.press(self.buttons(help_screen)[0].callback_data)
            self.assertIn("Страница 2/2", self.text(page))
            chosen = next(b for b in self.buttons(page) if b.callback_data.startswith("rdy:padd:"))
            name = chosen.text.split(" ", 1)[1]
            await self.press(chosen.callback_data)
            self.assertEqual(
                self.registry.get_schedule_plan("sound", "2026-11")["slots"]["2026-11-15"]["Микшер"],
                [name],
            )

        asyncio.run(run())

    def test_slot_editor_keeps_task_members_with_different_poll_answers(self):
        from bot.excel_parser import RosterMember

        self.registry.add_service_task(1001, "sound", "Микшер")
        self.registry.sync_service_rosters({"sound": [
            RosterMember(name, ("Микшер",)) for name in ("Анна", "Борис", "Вера")
        ]})
        for index, name in enumerate(("Анна", "Борис", "Вера"), 3001):
            self.registry.set_responsible_contact(1001, "sound", "Микшер", name, index)
        run = self.registry.create_readiness_run(
            "sound", "2026-11", status="open",
            dates=["2026-11-15", "2026-11-22"], poll_id="editor-poll",
        )
        self.registry.record_readiness_answer(
            "editor-poll", 3001, "", "Анна", ["2026-11-22"],
        )
        self.registry.record_readiness_answer(
            "editor-poll", 3003, "", "Вера", ["2026-11-15"],
        )
        self.registry.close_readiness_run(run["id"])
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=run["id"], dates=["2026-11-15"],
            tasks=[{"name": "Микшер", "needed": 1, "max": 1}],
            slots={"2026-11-15": {"Микшер": []}}, last_served={},
        )

        async def run_test():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:ptask:")
            ))
            labels = [b.text for b in self.buttons(slot)]
            self.assertIn("⚠️ Анна", labels)
            self.assertIn("⚪ Борис", labels)
            self.assertIn("✅ Вера", labels)
            self.assertIn("Сейчас:\n  —\n", self.text(slot))

        asyncio.run(run_test())

    def test_slot_day_button_compares_with_selected_date_without_task_day(self):
        from bot.excel_parser import RosterMember

        self.registry.add_service_task(1001, "sound", "Микшер")
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Анна", ("Микшер",)),
            RosterMember("Борис", ("Микшер",)),
        ]})
        self.registry.set_service_member_day(1001, "sound", "Анна", 0)
        self.registry.set_service_member_day(1001, "sound", "Борис", -1)
        self.plan({"2026-11-15": {"Микшер": ["Анна", "Борис"]}},
                  tasks=[{"name": "Микшер", "needed": 1, "max": 2}])

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            slot = await self.press(next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:ptask:")
            ))
            self.assertEqual(
                [b.text for b in self.buttons(slot) if b.callback_data.startswith("rdy:pday:")],
                ["📅 Борис (сб)"],
            )

        asyncio.run(run())

    def test_add_day_tasks_are_paired_in_quick_and_legacy_editors(self):
        names = ["Микшер", "Запись", "Пульт", "Сборка", "Камера"]
        self.plan(
            {"2026-11-15": {name: [] for name in names}},
            tasks=[{"name": name, "needed": 1} for name in names],
        )

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            quick_add = next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:pquick:")
                and b.callback_data.endswith(".add")
            )
            quick = await self.press(quick_add)
            quick_rows = quick.message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard
            self.assertEqual([len(row) for row in quick_rows], [2, 2, 1, 1])
            self.assertEqual(quick_rows[-1][0].text, "⬅️ К дате")
            quick_buttons = [button for row in quick_rows[:-1] for button in row]
            self.assertEqual(len(quick_buttons), len(names))
            for button in quick_buttons:
                self.assertTrue(button.callback_data.startswith("rdy:pbulktask:"))
                screen = await self.press(button.callback_data)
                index = int(button.callback_data.rsplit(".", 1)[1])
                self.assertIn(f"«{names[index]}»", self.text(screen))
                quick = await self.press(next(
                    b.callback_data for b in self.buttons(screen)
                    if b.callback_data.startswith("rdy:pbulkback:")
                ))

            legacy_init = quick_add.replace(
                "rdy:pquick:", "rdy:pbulkinit:", 1,
            ).removesuffix(".add")
            removal = await self.press(legacy_init)
            legacy = await self.press(next(
                b.callback_data for b in self.buttons(removal)
                if b.callback_data.startswith("rdy:pbulkkeep:")
            ))
            legacy_rows = legacy.message.answer.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard
            self.assertEqual([len(row) for row in legacy_rows], [2, 2, 1, 1, 1])
            self.assertEqual(
                [button.text for row in legacy_rows[:3] for button in row],
                [button.text for button in quick_buttons],
            )
            self.assertEqual(legacy_rows[-1][0].text, "⬅️ К участникам дня")

        asyncio.run(run())

    def test_bulk_editor_does_not_replace_newer_editor_after_async_load(self):
        self.registry.add_service_task(1001, "sound", "Микшер")
        self.plan(
            {"2026-11-15": {"Микшер": ["Алексей"]}},
            tasks=[{"name": "Микшер", "needed": 1}],
        )

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            remove = next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:pquick:") and b.callback_data.endswith(".remove")
            )
            add = next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:pquick:") and b.callback_data.endswith(".add")
            )
            started, release = asyncio.Event(), asyncio.Event()
            original_to_thread = asyncio.to_thread
            calls = 0

            async def delay_first(func, *args, **kwargs):
                nonlocal calls
                if func is schedule_plan.plan_summary:
                    calls += 1
                    if calls == 1:
                        started.set()
                        await release.wait()
                return await original_to_thread(func, *args, **kwargs)

            with patch("bot.handlers.asyncio.to_thread", side_effect=delay_first):
                old_task = asyncio.create_task(self.press(remove))
                await asyncio.wait_for(started.wait(), timeout=2)
                newer = await self.press(add)
                release.set()
                old = await old_task
            self.assertIn("Выберите задачу", self.text(newer))
            old.message.answer.assert_not_awaited()

            started.clear()
            release.clear()
            calls = 0
            with patch("bot.handlers.asyncio.to_thread", side_effect=delay_first):
                old_task = asyncio.create_task(self.press(remove))
                await asyncio.wait_for(started.wait(), timeout=2)
                newer = await self.press("rdy:pedit:sound:202611")
                release.set()
                old = await old_task
            self.assertIn("Выберите дату", self.text(newer))
            old.message.answer.assert_not_awaited()

        asyncio.run(run())

    def test_disabled_task_is_absent_from_edit_periods_and_buttons_without_renumbering(self):
        day = "2026-11-15"
        tasks = schedule_plan.plan_tasks(self.registry, "sound")
        for task in tasks:
            if task["name"] == "звук":
                task["day"] = -4
        self.plan({day: {"звук": [], "сборка": ["Борис"]}}, approved=False, tasks=tasks)
        self.registry.set_service_task_enabled(1001, "sound", "звук", False)
        original = self.registry.get_schedule_plan("sound", "2026-11")
        index = next(i for i, t in enumerate(tasks) if t["name"] == "сборка")

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            button, = [b for b in self.buttons(dates) if ":pdate:" in b.callback_data]
            self.assertTrue(button.text.endswith("🗓 15.11"))
            self.assertNotIn("⚠️", button.text)
            detail = await self.press(button.callback_data)
            task, = [b for b in self.buttons(detail) if ":ptask:" in b.callback_data]
            self.assertTrue(task.text.endswith("сборка"))
            self.assertTrue(task.callback_data.endswith(f".{index}"))
            slot = await self.press(task.callback_data)
            self.assertIn("Изменить › 15.11 › сборка", self.text(slot))
            detail = await self.transfer_button(slot, "К дате")
            help_screen = await self.transfer_button(detail, "Справка")
            self.assertIn("Изменить › 15.11 › Справка", self.text(help_screen))
            detail = await self.transfer_button(help_screen, "К дате")
            self.assertIn("Изменить › 15.11", self.text(detail))
            add = await self.transfer_button(detail, "Добавить")
            self.assertIn("Изменить › 15.11", self.text(add))
            role, = [b for b in self.buttons(add) if ":pbulktask:" in b.callback_data]
            self.assertTrue(role.text.endswith("сборка"))
            self.assertTrue(role.callback_data.endswith(f".{index}"))
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11"), original)

        asyncio.run(run())

    def test_disabled_task_cannot_be_opened_from_old_task_buttons(self):
        day = "2026-11-15"
        self.plan({day: {"звук": ["Анна"]}}, approved=False,
                  tasks=[{"name": "звук", "needed": 1, "max": 1}])
        original = self.registry.get_schedule_plan("sound", "2026-11")

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            detail = await self.transfer_button(dates, "15.11")
            add = await self.transfer_button(detail, "Добавить")
            self.registry.set_service_task_enabled(1001, "sound", "звук", False)
            stale = await self.transfer_button(add, "звук")
            self.assertNotIn("Анна", self.text(stale))
            self.assertFalse(any(":pbulktask:" in b.callback_data for b in self.buttons(stale)))
            stale = await self.transfer_button(detail, "звук")
            self.assertIn("Все задачи графика выключены", self.text(stale))
            self.assertNotIn("Анна", self.text(stale))
            actions = [b.callback_data.split(":")[1] for b in self.buttons(stale)]
            self.assertEqual(actions, ["pedit", "pdayhelp"])
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11"), original)

        asyncio.run(run())

    def test_disabling_task_rejects_old_clear_and_day_buttons(self):
        day = "2026-11-15"
        self.registry.bind_service_member(1001, "sound", "Анна", 3001, tasks=["звук"])
        self.registry.set_service_member_day(1001, "sound", "Анна", -1)
        self.plan({day: {"звук": ["Анна"]}}, approved=False,
                  tasks=[{"name": "звук", "needed": 1, "max": 1}])
        original = self.registry.get_schedule_plan("sound", "2026-11")

        async def run():
            for action in ("pclear", "pdset"):
                with self.subTest(action=action):
                    self.registry.set_service_task_enabled(1001, "sound", "звук", True)
                    _, slot = await self.open_editor_day_and_slot()
                    if action == "pdset":
                        slot = await self.press(next(
                            b.callback_data for b in self.buttons(slot) if ":pday:" in b.callback_data
                        ))
                    data = next(b.callback_data for b in self.buttons(slot)
                                if f":{action}:" in b.callback_data)
                    self.registry.set_service_task_enabled(1001, "sound", "звук", False)
                    stale = await self.press(data)
                    self.assertIn("выключена", self.text(stale) + str(stale.answer.await_args))
                    self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11"), original)

        asyncio.run(run())

    def test_disabling_task_while_removal_is_open_preserves_its_saved_slot(self):
        day = "2026-11-15"
        self.plan({day: {"звук": ["Анна"], "сборка": ["Борис"]}}, approved=False,
                  tasks=schedule_plan.plan_tasks(self.registry, "sound"))
        original = self.registry.get_schedule_plan("sound", "2026-11")

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            detail = await self.transfer_button(dates, "15.11")
            removal = await self.transfer_button(detail, "Удалить")
            self.assertIn("1. Анна", self.text(removal))
            self.registry.set_service_task_enabled(1001, "sound", "звук", False)
            result = await self.enter_candidate_number()
            self.assertIn("выключена", self.text(result))
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11"), original)

        asyncio.run(run())

    def test_quick_remove_skips_disabled_task_without_removing_its_assignment(self):
        day = "2026-11-15"
        self.plan({day: {"звук": ["Анна"], "сборка": ["Борис"]}}, approved=False,
                  tasks=schedule_plan.plan_tasks(self.registry, "sound"))
        self.registry.set_service_task_enabled(1001, "sound", "звук", False)

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            detail = await self.transfer_button(dates, "15.11")
            removal = await self.transfer_button(detail, "Удалить")
            self.assertIn("1. Борис", self.text(removal))
            self.assertNotIn("Анна", self.text(removal))
            await self.enter_candidate_number()
            plan = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(plan["slots"][day], {"звук": ["Анна"], "сборка": []})

        asyncio.run(run())

    def test_removal_numbers_follow_the_displayed_order_of_cleaning_dates(self):
        day, task = "2026-11-15", "Уборка"
        plan = {
            "service_id": "office_cleaning", "tasks": [{"name": task, "window": (-1, 1), "needed": 2}],
            "slots": {day: {task: ["А", "Б"]}}, "days": {day: {"А": 1, "Б": -1}},
        }
        assignments = []
        lines = schedule_plan.plan_day_lines(
            plan, day, {}, {}, (-1, 1), lambda *_: "", numbered_assignments=assignments,
        )
        self.assertEqual(assignments, [(task, "Б"), (task, "А")])
        self.assertEqual([line.strip() for line in lines if "•" in line], ["• 1. Б", "• 2. А"])

    def test_quick_remove_numbers_assignments_individually_and_respects_required_duty(self):
        day = "2026-11-15"
        head, duty = "Микшер", "Скатерти"
        for task in (head, duty):
            self.registry.add_service_task(1001, "sound", task)
        self.registry.set_task_dependency(1001, "sound", duty, [head], mode="required")
        self.registry.bind_service_member(1001, "sound", "Ольга", 3001, tasks=[head, duty])
        slots = {day: {head: ["Анна", "Ольга"], duty: ["Ольга"]}}
        handler = next(item.callback for item in self.router.message.handlers
                       if item.callback.__name__ == "on_service_parameter")

        async def run(numbers, expected):
            self.plan(slots, approved=False, tasks=self.registry.plan_tasks("sound"))
            dates = await self.press("rdy:pedit:sound:202611")
            screen = await self.press(next(
                b.callback_data for b in self.buttons(dates) if b.callback_data.startswith("rdy:pdate:")
            ))
            removal = await self.press(next(
                b.callback_data for b in self.buttons(screen)
                if b.callback_data.startswith("rdy:pquick:") and b.callback_data.endswith(".remove")
            ))
            link = '<a href="tg://user?id=3001">Ольга</a>'
            for line in ("1. Анна", f"2. {link}", f"3. {link}", "У каждого назначения свой номер"):
                self.assertIn(line, self.text(removal))
            self.assertIn(f"Микшер\n    • 1. Анна\n    • 2. {link}", self.text(removal))
            self.assertIn(f"Скатерти\n    • 3. {link}", self.text(removal))
            message = self.message(text=numbers)
            await handler(message)
            if numbers == "2":
                self.assertIn("не входит в смену", message.answer.await_args.args[0])
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11")["slots"][day], expected)

        for numbers, expected in (
            ("3", {head: ["Анна", "Ольга"], duty: []}),
            ("2, 3", {head: ["Анна"], duty: []}),
            ("2", slots[day]),
        ):
            with self.subTest(numbers=numbers):
                asyncio.run(run(numbers, expected))

    def test_removing_from_day_is_immediate_and_rejects_stale_input(self):
        from bot.excel_parser import RosterMember

        self.registry.add_service_task(1001, "sound", "Микшер")
        self.registry.add_service_task(1001, "sound", "Запись")
        self.registry.add_service_task(1001, "sound", "Пустая задача")
        for task in ("Микшер", "Запись", "Пустая задача"):
            self.registry.set_service_task_schedule_label(1001, "sound", task, True)
        self.registry.set_readiness_phrase(1001, "sound", "empty", "Пока нет")
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Анна", ("Микшер", "Запись")),
            RosterMember("Борис", ("Микшер",)),
        ]})
        for task in ("Микшер", "Запись"):
            self.registry.set_responsible_contact(
                1001, "sound", task, "Анна", 3001,
            )
        slots = {"2026-11-15": {"Микшер": ["Анна", "Борис"], "Запись": ["Анна"]}}
        self.plan(slots, tasks=[
            {"name": "Микшер", "needed": 1},
            {"name": "Запись", "needed": 1, "day": -3},
            {"name": "Пустая задача", "needed": 1},
        ])
        approved = self.registry.get_schedule_plan("sound", "2026-11")["approved"]

        async def run():
            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            for button in self.buttons(day):
                if button.callback_data.startswith("rdy:ptask:"):
                    self.assertNotIn("Анна", button.text)
                    self.assertNotIn("Борис", button.text)
            remove = next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:pquick:") and b.callback_data.endswith(".remove")
            )
            removal = await self.press(remove)
            text = self.text(removal)
            self.assertIn("🗓 Неделя", text)
            self.assertIn("Микшер", text)
            self.assertIn("Запись", text)
            self.assertIn("Пустая задача: Пока нет", text)
            self.assertIn('1. <a href="tg://user?id=3001">Анна</a>', text)
            self.assertIn('2. <a href="tg://user?id=3001">Анна</a>', text)
            self.assertIn("3. Борис", text)
            self.assertNotIn("Анна —", text)
            handler = next(
                item.callback for item in self.router.message.handlers
                if item.callback.__name__ == "on_service_parameter"
            )
            invalid = self.message(1001, "99")
            await handler(invalid)
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11")["slots"], slots)
            await handler(self.message(1001, "1"))
            current = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertEqual(current["slots"]["2026-11-15"]["Микшер"], ["Анна", "Борис"])
            self.assertEqual(current["slots"]["2026-11-15"]["Запись"], [])
            self.assertEqual(current["approved"], approved)

            dates = await self.press("rdy:pedit:sound:202611")
            day = await self.press(next(
                b.callback_data for b in self.buttons(dates)
                if b.callback_data.startswith("rdy:pdate:")
            ))
            await self.press(next(
                b.callback_data for b in self.buttons(day)
                if b.callback_data.startswith("rdy:pquick:") and b.callback_data.endswith(".remove")
            ))
            self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
            stale = self.message(1001, "1")
            await handler(stale)
            self.assertIn("График изменился", stale.answer.await_args.args[0])
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11")["slots"], slots)

        asyncio.run(run())

    def test_actual_days_from_adjacent_month_and_year(self):
        self.now = self.now.replace(year=2027, month=1)
        self.plan(
            {"2026-12-27": {"Микшер": ["На границе"], "Пульт": []}},
            month="2026-12",
            tasks=[
                {"name": "Микшер", "needed": 1, "day": 5},
                {"name": "Пульт", "needed": 1, "day": 5},
            ],
        )
        text = self.overview()
        self.assertIn("🗓 пт 01.01\n", text)
        self.assertIn("На границе", text)
        self.assertNotIn("Пульт", text)
        self.assertIn("\n  —", text)
        self.assertNotIn("27.12", text)
        self.assertIn("соседних утверждённых", text)

    def test_empty_tasks_remain_visible_in_draft_and_approved_snapshots(self):
        tasks = [
            {"name": "Микшер", "needed": 1},
            {"name": "Пульт", "needed": 1, "day": -3},
        ]
        slots = {"2026-11-15": {"Микшер": ["Человек"], "Пульт": []}}
        self.registry.add_service_task(1001, "sound", "Пульт")
        self.plan(slots, approved=False, tasks=tasks)
        self.registry.set_service_task_schedule_label(1001, "sound", "Пульт", True)
        draft = self.overview()
        self.assertIn("Пульт", draft)
        self.assertIn("🗓 чт 12.11\n  🎛️ Пульт: —", draft)
        self.plan(slots, tasks=tasks)
        self.plan(
            {"2026-11-15": {"Черновая задача": ["Черновик"]}},
            approved=False, tasks=[{"name": "Черновая задача", "needed": 1}],
        )
        approved = self.overview()
        self.assertIn("Пульт", approved)
        self.assertIn("🗓 чт 12.11\n  🎛️ Пульт: —", approved)
        self.assertIn("Человек", approved)
        self.assertNotIn("Черновая задача", approved)
        self.assertNotIn("Черновик", approved)

    def test_shifted_tasks_do_not_create_empty_sunday_in_overview(self):
        tasks = [{"name": "Микшер", "needed": 1, "day": -3}]
        for approved in (False, True):
            with self.subTest(approved=approved):
                self.plan(
                    {"2026-11-15": {"Микшер": ["Человек"]}},
                    approved=approved, tasks=tasks,
                )
                text = self.overview()
                self.assertIn("🗓 чт 12.11\n  • Человек", text)
                self.assertIn("Человек", text)
                self.assertNotIn("15.11", text)
                self.assertNotIn("Назначений нет.", text)

    def test_big_graph_pages_keep_actions_and_all_people(self):
        async def run():
            names = [f"Участник {index:03d} " + "И" * 25 for index in range(120)]
            self.plan({"2026-11-15": {"Микшер": names}})
            shown = await self.press("rdy:month:sound")
            texts = []
            for _ in range(10):
                texts.append(self.text(shown))
                buttons = self.buttons(shown)
                self.assertLessEqual(len(buttons), 16)
                self.assertEqual([item.text for item in buttons[:3]],
                                 ["✓ Нояб 2026", "Дек 2026 →", "Янв 2027 →"])
                self.assertTrue(all(len(item.callback_data.encode()) <= 64 for item in buttons))
                self.assertIn(
                    "rdy:pedit:sound:202611",
                    [b.callback_data for b in buttons],
                )
                self.assertIn("rdy:open:sound", [b.callback_data for b in buttons])
                self.assertIn("xls:graph:sound:202611", [b.callback_data for b in buttons])
                self.assertIn("rdy:summary:sound:202611", [b.callback_data for b in buttons])
                self.assertIn("spub:months:sound:202611", [b.callback_data for b in buttons])
                self.assertIn("spub:settings:sound:202611", [b.callback_data for b in buttons])
                self.assertTrue(any(b.text == "❓ Справка" for b in buttons))
                self.assertLessEqual(visible_units(self.text(shown)), 4096)
                next_page = next((item for item in buttons if item.text == "➡️ Далее"), None)
                if next_page is None:
                    break
                shown = await self.press(next_page.callback_data)
            self.assertGreater(len(texts), 1)
            for name in names:
                self.assertIn(name, "\n".join(texts))

        asyncio.run(run())

    def test_large_publication_preview_lists_whole_month_without_sending(self):
        async def run():
            names = [f"Участник {index:03d} " + "И" * 25 for index in range(120)]
            self.plan({"2026-11-15": {"Микшер": names}})
            shown = await self.press("spub:open:sound:202611")
            pages = []
            confirm = None
            for _ in range(10):
                pages.append(self.text(shown))
                self.assertLessEqual(visible_units(pages[-1]), 4096)
                self.assertEqual(sum(
                    isinstance(call.kwargs.get("reply_markup"), InlineKeyboardMarkup)
                    for call in shown.message.answer.await_args_list
                ), 1)
                buttons = {item.text: item.callback_data for item in self.buttons(shown)}
                self.assertTrue(all(len(item.encode()) <= 64 for item in buttons.values()))
                confirm = confirm or buttons["📤 Отправить"]
                self.assertEqual(buttons["📤 Отправить"], confirm)
                if "➡️ Далее" not in buttons:
                    break
                shown = await self.press(buttons["➡️ Далее"])
            self.assertGreater(len(pages), 1)
            for name in names:
                self.assertIn(name, "\n".join(pages))
            self.context.bot.send_message.assert_not_awaited()

        asyncio.run(run())

    def summary(self):
        return plain_text(month_overview(
            self.registry, 1001, "sound", self.now.date(), include_load=True,
        ))

    def test_yandex_opens_third_month_directly_and_returns_to_it(self):
        from bot.excel_parser import ServiceAssignment, ServiceEvent

        loader = self.context.load_upcoming_service_events
        loader.return_value = [
            ServiceEvent("sound", date(2027, 1, 3), (ServiceAssignment("звук", "Анна"),)),
        ]

        async def run():
            screen = await self.press("rdy:month:sound:202701.0", response_id=601)
            action = next(b.callback_data for b in self.buttons(screen) if b.text == "📥 Yandex")
            self.assertEqual(action, "xls:graph:sound:202701")
            await self.press("xls:graph:sound:202612", source_id=601)
            await self.press("xls:graph:sound:202702", source_id=601)
            loader.assert_not_awaited()
            preview = await self.press(action, source_id=601, response_id=602)
            self.assertIn("январь 2027", self.text(preview))
            self.assertNotIn("Выберите месяц", self.text(preview))
            self.assertEqual(loader.await_args.kwargs["since"], date(2026, 12, 26))
            self.assertEqual(loader.await_args.kwargs["required_month"], date(2027, 1, 1))
            cancel = next(b.callback_data for b in self.buttons(preview)
                          if b.callback_data.startswith("xls:no:"))
            back = await self.press(cancel, source_id=602, response_id=603)
            self.assertIn("✓ Янв 2027", [b.text for b in self.buttons(back)])
            loader.return_value = []
            missing = await self.press(action, source_id=603)
            self.assertIn("нет назначений", self.text(missing))
            self.assertIn("✓ Янв 2027", [b.text for b in self.buttons(missing)])
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2027-01"))

        asyncio.run(run())

    def test_excel_import_can_correct_an_ambiguous_previous_replacement(self):
        from bot.assignment_fields import AssignmentFieldResolutionError
        from bot.excel_parser import ServiceAssignment, ServiceEvent
        from bot import schedule_plan

        self.now = self.now.replace(month=12)
        self.plan({"2027-01-03": {"Микшер": ["Анна"]}}, month="2027-01")
        self.context.load_upcoming_service_events.return_value = [
            ServiceEvent("sound", date(2027, 1, 3), (ServiceAssignment("Микшер", "Борис"),)),
        ]
        with patch.object(schedule_plan, "approval_assignment_changes",
                          side_effect=AssignmentFieldResolutionError("ambiguous")):
            preview = asyncio.run(self.press("xls:load:sound:202701"))
        self.assertIn("Не удалось сравнить графики", self.text(preview))
        self.assertNotIn("Назначения не изменились", self.text(preview))
        self.assertTrue(any(b.callback_data.startswith("xls:ok:") for b in self.buttons(preview)))

    def test_excel_import_menu_preserves_month_and_formats_when_returning_from_help(self):
        from bot.excel_parser import ServiceAssignment, ServiceEvent
        from bot.navigation import back_callback

        self.now = self.now.replace(month=12)
        self.registry.set_schedule_publication_format(1001, "sound", "png")
        self.context.load_upcoming_service_events.return_value = [
            ServiceEvent("sound", date(2027, 1, 3), (ServiceAssignment("звук", "Анна"),)),
        ]

        def markup(callback):
            return callback.message.answer.await_args.kwargs["reply_markup"]

        def rows(callback):
            return [[button.text for button in row] for row in markup(callback).inline_keyboard]

        async def run():
            initial = await self.press("service:service_excel:sound", response_id=901)
            self.assertEqual(rows(initial), [
                ["Декабрь", "Январь"], ["У кого нет тг"], ["⬅️ Назад", "❓ Справка"],
            ])
            self.assertIn("январь 2027", self.text(initial))
            self.assertEqual(back_callback(markup(initial)), "rdy:month:sound")
            self.assertIn("service:service_sync:sound",
                          [button.callback_data for button in self.buttons(initial)])
            help_data = self.buttons(initial)[-1].callback_data
            self.assertEqual(help_data, "xls:help:sound:-")
            initial_help = await self.press(help_data, source_id=901, response_id=902)
            stale_load = await self.press(self.buttons(initial)[1].callback_data, source_id=901)
            stale_load.message.answer.assert_not_awaited()
            self.assertIn("заново", str(stale_load.answer.await_args))
            self.context.load_upcoming_service_events.assert_not_awaited()
            initial_back = back_callback(markup(initial_help))
            self.assertEqual(initial_back, "xls:menu:sound:-")
            restored = await self.press(initial_back, source_id=902, response_id=903)
            self.assertEqual(rows(restored), rows(initial))

            january = self.buttons(restored)[1].callback_data
            self.assertEqual(january, "xls:load:sound:202701")
            preview = await self.press(january, source_id=903)
            confirm = next(button.callback_data for button in self.buttons(preview)
                           if button.callback_data.startswith("xls:ok:"))
            imported = await self.press(confirm, response_id=904)
            self.assertEqual(rows(imported), [
                ["📤 Подготовить отправку"], ["Не отправлять"],
                ["Текстом", "✅ Картинкой"],
                ["У кого нет тг"], ["⬅️ Назад", "❓ Справка"],
            ])
            flows = [button.callback_data for button in self.buttons(imported)
                     if button.callback_data.startswith("spub:")]
            self.assertTrue(flows[0].startswith("spub:review:sound:202701."))
            self.assertEqual(flows[1:], ["spub:text:sound:202701", "spub:png:sound:202701"])
            help_data = self.buttons(imported)[-1].callback_data
            self.assertEqual(help_data, "xls:help:sound:202701")
            help_screen = await self.press(help_data, source_id=904, response_id=905)
            stale = await self.press(initial_back, source_id=902)
            stale.message.answer.assert_not_awaited()
            self.assertIn("заново", str(stale.answer.await_args))
            restored = await self.press(back_callback(markup(help_screen)), source_id=905, response_id=906)
            self.assertEqual(rows(restored), rows(imported))
            self.assertIn("вид отправки графика на январь 2027", self.text(restored))

            await self.press(help_data, source_id=906, response_id=907)
            nav = next(item.callback for item in self.router.message.handlers
                       if item.callback.__name__ == "on_nav_button")
            cancel = self.message(text="↩️ Отмена")
            cancel.answer.return_value = SimpleNamespace(message_id=908)
            with patch("bot.handlers.datetime", wraps=datetime) as clock:
                clock.now.side_effect = lambda tz=None: self.now if tz else datetime.now()
                await nav(cancel)
            restored = SimpleNamespace(message=cancel)
            self.assertEqual(rows(restored), rows(imported))
            graph = await self.press(back_callback(markup(restored)), source_id=908)
            self.assertIn("xls:graph:sound:202701",
                          [button.callback_data for button in self.buttons(graph)])
            sent_chats = [
                call.args[0] if call.args else call.kwargs.get("chat_id")
                for call in self.context.bot.send_message.await_args_list
            ]
            self.assertNotIn(-10055, sent_chats)

        asyncio.run(run())

    def test_excel_import_formats_require_enabled_service_with_telegram_or_max_chat(self):
        from bot.excel_parser import ServiceAssignment, ServiceEvent

        self.context.load_upcoming_service_events.return_value = [
            ServiceEvent("sound", date(2026, 11, 1), (ServiceAssignment("звук", "Анна"),)),
        ]

        def formats(screen):
            return [button.callback_data for button in self.buttons(screen)
                    if button.callback_data.startswith("spub:")]

        async def import_month(response_id):
            preview = await self.press("xls:load:sound:202611", source_id=response_id - 1)
            confirm = next(button.callback_data for button in self.buttons(preview)
                           if button.callback_data.startswith("xls:ok:"))
            return await self.press(confirm, response_id=response_id)

        async def run():
            self.registry.set_group_chat(1001, "sound", None, enabled=True)
            no_chat = await import_month(909)
            self.assertEqual(formats(no_chat), [])
            self.assertEqual(self.buttons(no_chat)[-1].callback_data, "xls:help:sound:202611")

            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            imported = await import_month(910)
            self.assertEqual(formats(imported)[1:], ["spub:text:sound:202611", "spub:png:sound:202611"])
            help_screen = await self.press(self.buttons(imported)[-1].callback_data,
                                           source_id=910, response_id=911)

            async def disable_during_ack(*args, **kwargs):
                self.registry.set_group_chat(1001, "sound", None, enabled=False)

            with patch("bot.handlers._answer_callback", side_effect=disable_during_ack):
                back = await self.press(self.buttons(help_screen)[0].callback_data,
                                        source_id=911, response_id=912)
            self.assertEqual(formats(back), [])
            help_data = self.buttons(back)[-1].callback_data
            self.assertEqual(help_data, "xls:help:sound:202611")

            self.registry.set_group_chat(1001, "sound", None, enabled=True)
            help_screen = await self.press(help_data, source_id=912, response_id=913)
            back_data = self.buttons(help_screen)[0].callback_data
            self.assertEqual(back_data, "xls:menu:sound:202611")
            restored = await self.press(back_data, source_id=913, response_id=914)
            self.assertEqual(formats(restored), formats(imported))

        asyncio.run(run())

    def test_auto_help_and_next_month_preserve_approved_current_graph(self):
        self.registry.add_service_task(1001, "sound", "Микшер")
        self.registry.set_responsible_contact(1001, "sound", "Микшер", "A", 3001)
        self.plan({"2026-11-15": {"Микшер": ["A"]}})
        before = self.registry.get_schedule_plan("sound", "2026-11")

        async def run():
            shown = await self.press("rdy:pfree:sound:202611", 2001)
            self.assertIn("График уже составлен", self.text(shown))
            buttons = self.buttons(shown)
            self.assertLessEqual(len(buttons), 6)
            help_button = next(b for b in buttons if b.text == "❓ Справка")
            help_screen = await self.press(help_button.callback_data, 2001)
            for text in ("Изменить", "Пересчитать", "ручные правки", "Утвердить",
                         "До утверждения", "К графику"):
                self.assertIn(text, self.text(help_screen))
            returned = await self.press(self.buttons(help_screen)[0].callback_data, 2001)
            self.assertIn("График", self.text(returned))
            self.assertNotIn("Авто с названием месяца", self.text(help_screen))
            back = next(b for b in self.buttons(returned) if b.text == "⬅️ К графику")
            graph = await self.press(back.callback_data, 2001)
            december = next(b for b in self.buttons(graph) if b.callback_data == "rdy:month:sound:202612.0")
            selected = await self.press(december.callback_data, 2001)
            next_button = next(b for b in self.buttons(selected) if b.text == "🧮 Авто")
            self.assertEqual(next_button.callback_data, "rdy:pfree:sound:202612")
            following = await self.press(next_button.callback_data, 2001)
            self.assertIn("декабрь 2026", self.text(following))
            self.assertFalse(any(b.callback_data.startswith("rdy:pfree:") for b in self.buttons(following)))
            draft = self.registry.get_schedule_plan("sound", "2026-12")
            self.assertIsNone(draft["run_id"])
            self.assertIsNone(draft["approved"])
            self.assertTrue(any(names for tasks in draft["slots"].values()
                                for names in tasks.values()))
            await self.press(next_button.callback_data, 2001)
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-12"), draft)
            denied = await self.press(help_button.callback_data, 9999)
            self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11"), before)
            self.context.load_upcoming_service_events.assert_not_awaited()
            self.context.bot.send_message.assert_not_awaited()
        asyncio.run(run())

    def test_auto_month_link_crosses_year_and_blocks_unrelated_months(self):
        self.now = self.now.replace(month=12)
        self.plan({"2026-12-06": {"Микшер": ["A"]}}, month="2026-12")

        async def run():
            shown = await self.press("rdy:pfree:sound:202612")
            self.assertFalse(any(b.callback_data.startswith("rdy:pfree:") for b in self.buttons(shown)))
            self.assertTrue(all(len(b.callback_data.encode()) <= 64 for b in self.buttons(shown)))
            graph = await self.press("rdy:month:sound:202702.0", response_id=601)
            auto = next(b.callback_data for b in self.buttons(graph) if b.text == "🧮 Авто")
            self.assertEqual(auto, "rdy:pfree:sound:202702")
            for action in ("automonths:sound:202702", "autohelp:sound:202702", "pfree:sound:202611",
                           "pfree:sound:202703", "pfree:sound:202701", "pfree:sound:202702.0"):
                expired = await self.press(f"rdy:{action}", source_id=601)
                self.assertIn("устарел", expired.answer.await_args.args[0])
                expired.message.answer.assert_not_awaited()
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2027-02"))
            third = await self.press(auto, source_id=601)
            self.assertIn("График › Авто › февраль 2027", self.text(third))
            self.assertFalse(any(b.callback_data.startswith("rdy:pfree:") for b in self.buttons(third)))
            self.assertIsNotNone(self.registry.get_schedule_plan("sound", "2027-02"))
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2027-01"))
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2026-11"))
            help_screen = await self.press(next(
                b.callback_data for b in self.buttons(third) if b.text == "❓ Справка"
            ))
            self.assertIn("февраль 2027 › Справка", self.text(help_screen))
            returned = await self.press(self.buttons(help_screen)[0].callback_data)
            back = next(b.callback_data for b in self.buttons(returned) if b.text == "⬅️ К графику")
            self.assertEqual(back, "rdy:month:sound:202702.0")
            self.assertIn("✓ Февр 2027", [b.text for b in self.buttons(await self.press(back))])
        asyncio.run(run())

    def test_auto_layout_and_breadcrumb_preserve_draft_and_approved_data(self):
        async def run():
            for month, day in (("2026-11", "2026-11-22"), ("2026-12", "2026-12-06")):
                for state in ("edited", "approved", "dirty"):
                    slots = {day: {"Микшер": ["A"]}}
                    self.plan(slots, approved=state != "edited", month=month)
                    if state == "edited":
                        self.registry.set_schedule_slots(1001, "sound", month, slots)
                    if state == "dirty":
                        self.plan({day: {"Микшер": ["B"]}}, approved=False, month=month)
                    before = self.registry.get_schedule_plan("sound", month)
                    shown = await self.press(f"rdy:pfree:sound:{month.replace('-', '')}")
                    self.assertIn("ЗВУК › График › Авто ›", self.text(shown))
                    self.assertNotIn("График › Опрос", self.text(shown))
                    rows = shown.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
                    self.assertEqual(
                        [b.text for b in rows[-1]], ["⬅️ К графику", "❓ Справка"],
                    )
                    self.assertEqual([b.text for b in rows[0]], ["✏️ Изменить", "🔄 Пересчитать"])
                    self.assertEqual(len(rows), 2 if state == "approved" else 3)
                    if state != "approved":
                        self.assertEqual(len(rows[1]), 1)
                        self.assertTrue(rows[1][0].text.startswith("✅ Утвердить"))
                    self.assertEqual(self.registry.get_schedule_plan("sound", month), before)
            self.context.bot.send_message.assert_not_awaited()

        asyncio.run(run())

    def test_auto_preserves_unedited_month_until_explicit_recalculation(self):
        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        self.registry.set_responsible_contact(1001, "sound", "звук", "Анна", 3001)
        self.plan(
            {"2026-11-29": {"звук": ["Анна"]}},
            tasks=[{"name": "звук", "needed": 1, "max": 1}],
        )
        self.registry.set_schedule_slots(1001, "sound", "2026-11", {"2026-11-29": {"звук": []}})

        async def run():
            november = self.registry.get_schedule_plan("sound", "2026-11")
            graph = await self.press("rdy:month:sound:202612.0")
            next_month = next(b.callback_data for b in self.buttons(graph) if b.text == "🧮 Авто")
            self.assertEqual(next_month, "rdy:pfree:sound:202612")
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2026-12"))
            await self.press(next_month)
            initial = self.registry.get_schedule_plan("sound", "2026-12")
            self.assertEqual(initial["last_served"], {"Анна": "2026-11-29"})
            self.assertEqual(initial["slots"]["2026-12-06"]["звук"], ["Анна"])

            self.registry.set_service_task_enabled(1001, "sound", "спевка", True)
            self.registry.set_responsible_contact(1001, "sound", "спевка", "Борис", 3002)
            with patch("bot.schedule_plan.prepare_draft") as prepare:
                shown = await self.press(next_month)
                prepare.assert_not_awaited()
            self.assertIn("График уже составлен", self.text(shown))
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-12"), initial)
            recalc = next(b.callback_data for b in self.buttons(shown) if b.text == "🔄 Пересчитать")
            await self.press(recalc)
            refreshed = self.registry.get_schedule_plan("sound", "2026-12")
            self.assertEqual(refreshed["slots"]["2026-12-06"]["спевка"], ["Борис"])
            self.assertIsNone(refreshed["approved"])
            with patch.object(
                self.registry, "save_schedule_draft", wraps=self.registry.save_schedule_draft,
            ) as save_draft:
                await self.press(next_month)
                save_draft.assert_not_called()
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-12"), refreshed)

            self.registry.set_schedule_slots(1001, "sound", "2026-12", refreshed["slots"])
            self.registry.set_service_task_enabled(1001, "sound", "спевка", False)
            shown = await self.press(next_month)
            recalc = next(b.callback_data for b in self.buttons(shown) if b.text == "🔄 Пересчитать")
            confirm = await self.press(recalc)
            self.assertIn("Пересчитать график на декабрь 2026", self.text(confirm))
            confirmed = next(b.callback_data for b in self.buttons(confirm) if b.text == "✅ Да, пересчитать")
            await self.press(confirmed)
            december = self.registry.get_schedule_plan("sound", "2026-12")
            self.assertNotIn("спевка", december["slots"]["2026-12-06"])
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11"), november)
            self.context.load_upcoming_service_events.assert_not_awaited()
            self.context.bot.send_message.assert_not_awaited()

        asyncio.run(run())

    def test_plan_editor_orders_tasks_without_changing_original_callback_indices(self):
        names = ["пироги", "Скатерти", "в смене", "старший"]
        self.registry.add_service_task(1001, "kitchen", "Скатерти")
        self.registry.save_schedule_draft(
            "kitchen", "2026-11", run_id=None, dates=["2026-11-22"],
            tasks=[{"name": name, "needed": 1, "max": 1} for name in names],
            slots={"2026-11-22": {name: [f"A{index}"] for index, name in enumerate(names)}},
            last_served={},
        )
        before = self.registry.get_schedule_plan("kitchen", "2026-11")

        async def run():
            dates = await self.press("rdy:pedit:kitchen:202611")
            day_button = next(
                b for b in self.buttons(dates) if b.callback_data.startswith("rdy:pdate:")
            )
            self.assertIn("КУХНЯ › График › Изменить", self.text(dates))
            self.assertEqual(day_button.text, "🗓 22.11")
            day = await self.press(day_button.callback_data)
            self.assertIn("КУХНЯ › График › Изменить › 22.11", self.text(day))
            choices = [
                b for b in self.buttons(day) if b.callback_data.startswith("rdy:ptask:")
            ]
            self.assertEqual(
                [int(b.callback_data.split(".")[-1]) for b in choices], [3, 2, 1, 0],
            )
            self.assertEqual(
                [next(name for name in names if name in b.text) for b in choices],
                ["старший", "в смене", "Скатерти", "пироги"],
            )
            for button in choices:
                task = await self.press(button.callback_data)
                index = int(button.callback_data.split(".")[-1])
                self.assertIn(f"› {names[index]}", self.text(task))
            self.assertEqual(self.registry.get_schedule_plan("kitchen", "2026-11"), before)

        asyncio.run(run())

    def test_auto_current_month_opens_its_existing_poll(self):
        run = self.registry.create_readiness_run(
            "sound", "2026-11", status="open", dates=["2026-11-22"],
            deadline="2026-11-25T18:00:00+00:00",
        )
        self.registry.create_readiness_run(
            "sound", "2026-12", status="open", dates=["2026-12-06"],
            deadline="2026-11-28T18:00:00+00:00",
        )

        async def check():
            shown = await self.press("rdy:pfree:sound:202611")
            self.assertIn("Ход опроса", self.text(shown))
            self.assertIn("ноябрь 2026", self.text(shown))
            self.assertNotIn("декабрь 2026", self.text(shown))
            back = next(b.callback_data for b in self.buttons(shown) if b.text == "⬅️ К графику")
            self.assertEqual(back, "rdy:month:sound:202611.0")

            self.registry.close_readiness_run(run["id"])
            shown = await self.press("rdy:pfree:sound:202611")
            self.assertIn("завершён", self.text(shown))
            self.assertIn("ноябрь 2026", self.text(shown))
            self.assertIn("rdy:plan:sound:202611", [b.callback_data for b in self.buttons(shown)])
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2026-11"))
            self.context.bot.send_message.assert_not_awaited()

        asyncio.run(check())

    def test_auto_opens_saved_poll_or_excel_plan_before_poll_progress(self):
        self.registry.bind_service_member(1001, "sound", "Анна", 501, tasks=["звук"])

        async def check(month, day, source):
            run = self.registry.create_readiness_run(
                "sound", month, status="open", dates=[day],
                deadline="2026-11-25T18:00:00+00:00",
            )
            slots = {day: {"звук": ["Анна"]}}
            if source == "Excel":
                self.registry.import_excel_plan(
                    1001, "sound", month, dates=[day], tasks=self.registry.plan_tasks("sound"),
                    slots=slots, days={},
                )
            else:
                self.registry.close_readiness_run(run["id"])
                self.registry.save_schedule_draft(
                    "sound", month, run_id=run["id"], dates=[day], slots=slots,
                    tasks=[{"name": "звук", "needed": 1}], last_served={},
                )
            before = self.registry.get_schedule_plan("sound", month)
            arg = month.replace("-", "")
            with patch("bot.schedule_plan.prepare_draft") as prepare:
                shown = await self.press(f"rdy:pfree:sound:{arg}")
                self.assertIn(f"График › {source} ›", self.text(shown))
                help_screen = await self.press(next(
                    b.callback_data for b in self.buttons(shown) if b.text == "❓ Справка"
                ))
                self.assertIn(f"График › {source} ›", self.text(help_screen))
                returned = await self.press(self.buttons(help_screen)[0].callback_data)
                self.assertIn(f"График › {source} ›", self.text(returned))
                if source == "Опрос":
                    back = next(b.callback_data for b in self.buttons(returned) if b.text == "⬅️ К опросу")
                    returned = await self.press(back)
                    self.assertIn("завершён", self.text(returned))
                back = next(b.callback_data for b in self.buttons(returned) if b.text == "⬅️ К графику")
                self.assertEqual(back, f"rdy:month:sound:{arg}.0")
                self.assertEqual(self.registry.get_schedule_plan("sound", month), before)
                prepare.assert_not_awaited()

        for month, day, source in (
            ("2026-11", "2026-11-22", "Excel"), ("2026-12", "2026-12-06", "Опрос"),
            ("2027-01", "2027-01-03", "Опрос"),
        ):
            with self.subTest(month=month):
                asyncio.run(check(month, day, source))

    def test_auto_help_and_back_do_not_rebuild_a_restarted_poll(self):
        async def check():
            self.plan({"2026-12-06": {"звук": []}}, approved=False, month="2026-12")
            shown = await self.press("rdy:pfree:sound:202612")
            help_data = next(b.callback_data for b in self.buttons(shown) if b.text == "❓ Справка")
            help_screen = await self.press(help_data)
            run = self.registry.create_readiness_run(
                "sound", "2026-12", status="open", dates=["2026-12-06"],
                deadline="2026-11-25T18:00:00+00:00",
            )
            self.registry.close_readiness_run(run["id"])
            before = self.registry.get_schedule_plan("sound", "2026-12")
            with patch("bot.schedule_plan.prepare_draft") as prepare:
                for data in (self.buttons(help_screen)[0].callback_data, help_data):
                    stale = await self.press(data)
                    self.assertIn("График изменился", self.text(stale))
                    self.assertIn("✓ Дек 2026", [b.text for b in self.buttons(stale)])
                prepare.assert_not_awaited()
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-12"), before)

        asyncio.run(check())

    def test_previous_month_poll_card_returns_to_available_poll_menu(self):
        run = self.registry.create_readiness_run(
            "sound", "2026-10", status="open", dates=["2026-10-25"],
            deadline="2026-10-24T18:00:00+00:00",
        )
        self.registry.close_readiness_run(run["id"])
        self.registry.save_schedule_draft(
            "sound", "2026-10", run_id=run["id"], dates=["2026-10-25"],
            tasks=[{"name": "звук", "needed": 1}], slots={"2026-10-25": {"звук": []}},
            last_served={},
        )

        async def check():
            card = await self.press("rdy:plan:sound:202610")
            help_data = next(b.callback_data for b in self.buttons(card) if b.text == "❓ Справка")
            help_screen = await self.press(help_data)
            self.assertIn("К опросу — открыть раздел опросов", self.text(help_screen))
            card = await self.press(self.buttons(help_screen)[0].callback_data)
            back = next(b.callback_data for b in self.buttons(card) if b.text == "⬅️ К опросу")
            self.assertEqual(back, "rdy:open:sound")
            menu = await self.press(back)
            self.assertIn("Опрос готовности", self.text(menu))
            self.assertNotIn("устарел", self.text(menu))

        asyncio.run(check())

    def test_stale_auto_help_and_back_leave_new_editor_intact(self):
        day = "2026-11-15"
        self.plan({day: {"звук": ["Анна"]}}, approved=False, tasks=[{"name": "звук", "needed": 1}])

        async def check():
            dates = await self.press("rdy:pedit:sound:202611")
            detail = await self.transfer_button(dates, "15.11")
            remove = next(b.callback_data for b in self.buttons(detail) if b.callback_data.endswith(".remove"))
            await self.press(remove, response_id=905)
            for action in ("phelp", "pview", "open", "help"):
                stale = await self.press(f"rdy:{action}:sound:202612", source_id=901)
                self.assertIn("устарел", stale.answer.await_args.args[0])
                stale.message.answer.assert_not_awaited()
            await self.enter_candidate_number()
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11")["slots"][day]["звук"], [])

        asyncio.run(check())

    def test_auto_and_back_do_not_replace_newer_screen(self):
        from bot import readiness

        run = self.registry.create_readiness_run(
            "sound", "2026-11", status="open", dates=["2026-11-22"],
            deadline="2026-11-25T18:00:00+00:00",
        )
        self.registry.close_readiness_run(run["id"])
        self.plan({"2026-12-06": {"звук": []}}, approved=False, month="2026-12")
        to_thread = asyncio.to_thread

        async def check(data):
            started = asyncio.Event()
            release = asyncio.Event()

            async def delay_summary(func, *args, **kwargs):
                if func in (readiness.summarize, schedule_plan.plan_summary):
                    started.set()
                    await release.wait()
                return await to_thread(func, *args, **kwargs)

            await self.press("rdy:month:sound:202611.0", response_id=901)
            with patch("bot.handlers.asyncio.to_thread", side_effect=delay_summary):
                old = asyncio.create_task(self.press(data, source_id=901, response_id=902))
                await asyncio.wait_for(started.wait(), timeout=3)
                await self.press("rdy:month:sound:202612.0", response_id=903)
                release.set()
                old_response = await old
            old_response.message.answer.assert_not_awaited()

        for data in ("rdy:pfree:sound:202611", "rdy:open:sound:202611", "rdy:pview:sound:202612"):
            with self.subTest(data=data):
                asyncio.run(check(data))

    def test_auto_does_not_show_plan_if_admin_access_revoked_during_summary(self):
        self.plan({"2026-11-15": {"звук": []}}, approved=False)
        original = schedule_plan.plan_summary

        def revoke_during_summary(*args, **kwargs):
            result = original(*args, **kwargs)
            self.registry.remove_service_admin(1001, "sound", 2001)
            return result

        with patch("bot.schedule_plan.plan_summary", side_effect=revoke_during_summary) as summary:
            result = asyncio.run(self.press("rdy:pfree:sound:202611", actor=2001))
        summary.assert_called_once()
        result.message.answer.assert_not_awaited()

    def test_auto_rechecks_admin_inside_draft_write_transaction(self):
        original = self.registry.save_schedule_draft

        def revoke_before_write(*args, **kwargs):
            self.registry.remove_service_admin(1001, "sound", 2001)
            return original(*args, **kwargs)

        with patch.object(self.registry, "save_schedule_draft", side_effect=revoke_before_write) as save:
            result = asyncio.run(self.press("rdy:pfree:sound:202611", actor=2001))
        save.assert_called_once()
        self.assertIsNone(self.registry.get_schedule_plan("sound", "2026-11"))
        result.message.answer.assert_not_awaited()

    def test_auto_rejects_a_month_button_from_an_obsolete_screen(self):
        async def check():
            await self.press("rdy:month:sound:202611.0", response_id=901)
            await self.press("rdy:month:sound:202612.0", response_id=903)
            with patch("bot.handlers.clean_previous_message", new=AsyncMock()) as clean:
                old = await self.press("rdy:pfree:sound:202611", source_id=901, response_id=904)
                clean.assert_not_awaited()
            self.assertIn("устарел", old.answer.await_args.args[0])
            old.message.answer.assert_not_awaited()
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2026-11"))
            current = await self.press("rdy:pfree:sound:202612", source_id=903, response_id=905)
            self.assertIn("декабрь 2026", self.text(current))
            self.assertIsNotNone(self.registry.get_schedule_plan("sound", "2026-12"))

        asyncio.run(check())

    def test_auto_stops_if_screen_changes_during_cleanup(self):
        async def check():
            await self.press("rdy:month:sound:202611.0", response_id=901)
            started = asyncio.Event()
            release = asyncio.Event()

            async def delay_cleanup(message, *_args, **_kwargs):
                if getattr(message, "message_id", None) == 901:
                    started.set()
                    await release.wait()

            with patch("bot.handlers.clean_previous_message", side_effect=delay_cleanup):
                old = asyncio.create_task(
                    self.press("rdy:pfree:sound:202611", source_id=901, response_id=902)
                )
                try:
                    await asyncio.wait_for(started.wait(), timeout=3)
                    await self.press("rdy:month:sound:202612.0", response_id=903)
                finally:
                    release.set()
                    stale = await old
            stale.message.answer.assert_not_awaited()
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2026-11"))

        asyncio.run(check())

    def test_auto_creation_neither_saves_nor_replaces_newer_screen_after_navigation(self):
        from bot import schedule_plan

        prepare_draft = schedule_plan.prepare_draft

        async def check():
            before = self.registry.get_schedule_plan("sound", "2026-12")
            self.registry.set_service_task_enabled(1001, "sound", "спевка", True)
            await self.press("rdy:month:sound:202612.0", response_id=901)
            started = asyncio.Event()
            release = asyncio.Event()

            async def delay_refresh(*args, **kwargs):
                result = await prepare_draft(*args, **kwargs)
                self.assertIn("спевка", result[0]["slots"]["2026-12-06"])
                started.set()
                await release.wait()
                return result

            with patch("bot.schedule_plan.prepare_draft", side_effect=delay_refresh):
                old = asyncio.create_task(
                    self.press("rdy:pfree:sound:202612", source_id=901, response_id=902)
                )
                await asyncio.wait_for(started.wait(), timeout=3)
                await self.press("rdy:month:sound:202611.0", response_id=903)
                release.set()
                old_response = await old
            old_response.message.answer.assert_not_awaited()
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-12"), before)

        asyncio.run(check())

    def test_auto_creation_preserves_concurrent_draft_during_preparation(self):
        from bot import schedule_plan

        self.registry.set_service_task_enabled(1001, "sound", "спевка", False)
        self.registry.set_responsible_contact(1001, "sound", "звук", "Анна", 3001)
        prepare_draft = schedule_plan.prepare_draft

        async def save_after_calculation(*args, **kwargs):
            result = await prepare_draft(*args, **kwargs)
            self.assertIn("Анна", result[0]["slots"]["2026-12-06"]["звук"])
            self.plan({"2026-12-06": {"звук": []}}, approved=False, month="2026-12",
                      tasks=[{"name": "звук", "needed": 1}])
            return result

        async def check():
            with patch("bot.schedule_plan.prepare_draft", side_effect=save_after_calculation):
                result = await self.press("rdy:pfree:sound:202612")
            self.assertIn("График изменился во время расчёта", self.text(result))
            stored = self.registry.get_schedule_plan("sound", "2026-12")
            self.assertEqual(stored["slots"], {"2026-12-06": {"звук": []}})

        asyncio.run(check())

    def test_auto_rejects_roster_changes_even_without_an_existing_assignment(self):
        from bot import schedule_plan

        self.registry.set_service_task_enabled(1001, "sound", "спевка", False)
        prepare_draft = schedule_plan.prepare_draft

        async def check(month, day):
            self.registry.set_responsible_contact(1001, "sound", "звук", "Анна", 3001)
            before = self.registry.get_schedule_plan("sound", month)

            async def remove_after_calculation(*args, **kwargs):
                result = await prepare_draft(*args, **kwargs)
                self.assertIn("Анна", result[0]["slots"][day]["звук"])
                self.registry.remove_service_member(2001, "sound", "Анна")
                self.assertEqual(self.registry.get_schedule_plan("sound", month), before)
                return result

            with patch("bot.schedule_plan.prepare_draft", side_effect=remove_after_calculation):
                result = await self.press(f"rdy:pfree:sound:{month.replace('-', '')}")
            self.assertIn("Состав изменился во время расчёта", self.text(result))
            self.assertEqual(self.registry.get_schedule_plan("sound", month), before)

        asyncio.run(check("2026-12", "2026-12-06"))

    def test_auto_next_month_does_not_bypass_existing_readiness_poll(self):
        run = self.registry.create_readiness_run(
            "sound", "2026-12", status="open", dates=["2026-12-06"],
            deadline="2026-11-25T18:00:00+00:00",
        )

        async def check():
            shown = await self.press("rdy:pfree:sound:202612", 2001)
            self.assertIn("Опрос этого месяца уже есть", self.text(shown))
            self.assertIsNone(self.registry.get_schedule_plan("sound", "2026-12"))
            self.assertEqual(self.registry.get_readiness_run("sound", "2026-12"), run)
        asyncio.run(check())

    def test_summary_load_uses_effective_graph_previous_replacements_and_ignores_draft(self):
        self.registry.add_service_task(1001, "sound", "Микшер")
        for name, telegram_id in (("Алексей", 3001), ("Мария", 3002), ("Борис", 3003)):
            self.registry.set_responsible_contact(1001, "sound", "Микшер", name, telegram_id)
        self.plan({"2026-10-04": {"Микшер": ["Алексей"]}}, month="2026-10")
        self.registry.set_replacement(
            "sound", "2026-10-04", "Микшер", "Алексей", "Мария", 3002, "", "admin", 1001,
        )
        self.plan({
            "2026-11-01": {"Микшер": ["Алексей"]},
            "2026-11-15": {"Микшер": ["Мария"]},
        })
        self.registry.set_replacement(
            "sound", "2026-11-01", "Микшер", "Алексей", "Мария", 3002, "", "admin", 1001,
        )
        self.plan({"2026-11-22": {"Микшер": ["Черновик"]}}, approved=False)
        text = self.summary()
        self.assertIn("2 — Мария · интервалы, нед.: 4, 2", text)
        self.assertIn("0 — Алексей", text)
        self.assertIn("0 — Борис", text)
        self.assertNotIn("Черновик", text)
        self.assertIn("неутверждённые правки", text)
        self.assertNotIn("0 — Алексей · интервалы", text)

    def test_summary_keeps_namesakes_load_history_and_replacements_separate(self):
        for task in ("Микшер", "Монтаж", "Запас"):
            self.registry.add_service_task(1001, "sound", task)
        for task, telegram_id, username in (
            ("Микшер", 3101, "gleb_one"), ("Монтаж", 3102, "gleb_two"),
            ("Запас", 3103, "gleb_three"),
        ):
            self.registry.set_responsible_contact(
                1001, "sound", task, "Глеб", telegram_id, username,
            )
        # Legacy per-task bindings can contain separate accounts with one name.
        with self.registry._connection() as connection:
            for task, telegram_id, username in (
                ("Микшер", 3101, "gleb_one"), ("Монтаж", 3102, "gleb_two"),
            ):
                connection.execute(
                    "UPDATE responsible_contacts SET telegram_id = ?, username = ? "
                    "WHERE service_id = 'sound' AND task = ?",
                    (telegram_id, username, task),
                )
        people = self.registry.readiness_people("sound")
        keys = {person["telegram_id"]: person["key"] for person in people}
        self.assertEqual(len(set(keys.values())), 3)
        tasks = [{"name": task, "needed": 1} for task in ("Микшер", "Монтаж", "Запас")]
        self.plan({
            "2026-10-04": {"Микшер": [keys[3101]]},
            "2026-10-25": {"Монтаж": [keys[3102]]},
        }, month="2026-10", tasks=tasks)
        self.plan({
            "2026-11-01": {"Микшер": [keys[3101]]},
            "2026-11-08": {"Монтаж": [keys[3102]]},
            "2026-11-15": {"Микшер": [keys[3101]]},
        }, tasks=tasks)
        text = self.summary()
        self.assertIn("2 — Глеб (@gleb_one) · интервалы, нед.: 4, 2", text)
        self.assertIn("1 — Глеб (@gleb_two) · интервалы, нед.: 2", text)
        self.assertIn("0 — Глеб (@gleb_three)", text)
        saved = self.registry.get_schedule_plan("sound", "2026-11")
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=saved["dates"],
            tasks=tasks, slots=saved["slots"],
            last_served={keys[3101]: "2026-10-04", keys[3102]: "2026-10-25"},
        )
        with patch.object(self.registry, "list_approved_schedule_plans", return_value=[]):
            text = self.summary()
        self.assertIn("2 — Глеб (@gleb_one) · интервалы, нед.: 4, 2", text)
        self.assertIn("1 — Глеб (@gleb_two) · интервалы, нед.: 2", text)
        # A same-name substitute is identified by Telegram, not by the task permit.
        with patch.object(self.registry, "list_replacements", side_effect=lambda service, day: [
            {"task": "Микшер", "old_name": "Глеб", "new_name": "Глеб",
             "telegram_id": 3102},
        ] if day in {"2026-10-04", "2026-11-01"} else []):
            text = self.summary()
        self.assertIn("1 — Глеб (@gleb_one) · интервалы, нед.: нет данных", text)
        self.assertIn("2 — Глеб (@gleb_two) · интервалы, нед.: 1, 1", text)
        self.assertIn("0 — Глеб (@gleb_three)", text)

    def test_summary_draft_missing_history_own_days_and_same_day_duty(self):
        self.plan({
            "2026-11-01": {"Микшер": ["A"], "Дополнительная": ["A"]},
            "2026-11-08": {"Микшер": ["A"], "Дополнительная": []},
        }, approved=False, tasks=[
            {"name": "Микшер", "needed": 1, "day": 0},
            {"name": "Дополнительная", "needed": 1, "day": 0},
        ])
        text = self.summary()
        self.assertIn("Не утверждён", text)
        self.assertIn("2 — A (без Telegram) · интервалы, нед.: нет данных, 1", text)
        self.registry.set_schedule_day(1001, "sound", "2026-11", "2026-11-08", "A", 3)
        text = self.summary()
        self.assertIn("🗓 ср 11.11\n", text)
        self.assertIn("нет данных, 1.4", text)

    def test_summary_uses_saved_history_when_no_prior_approved_graph(self):
        self.registry.add_service_task(1001, "sound", "Микшер")
        self.registry.set_responsible_contact(1001, "sound", "Микшер", "A", 3001)
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=["2026-11-01"],
            tasks=[{"name": "Микшер", "needed": 1}], slots={"2026-11-01": {"Микшер": ["A"]}},
            last_served={"A": "2026-10-04"},
        )
        self.assertIn("1 — A · интервалы, нед.: 4", self.summary())
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        before_approval = plain_text(schedule_plan.plan_text(
            "ЗВУК", plan, schedule_plan.plan_summary(self.registry, plan, None),
            self.context.timezone,
        ))
        self.assertIn("1 — A · интервалы, нед.: 4", before_approval)

    def test_workload_intervals_are_chronological_unique_actual_days(self):
        people = [{"key": "A", "name": "A", "telegram_id": 1}]
        text = "\n".join(workload_lines(
            {"A": {date(2026, 11, 15), date(2026, 11, 1), date(2026, 11, 11)}},
            people, {"A": "2026-10-04"},
        ))
        self.assertIn("3 — A · интервалы, нед.: 4, 1.4, 0.6", text)

    def test_summary_button_months_refresh_permissions_and_no_writes(self):
        async def run():
            self.plan({"2026-11-15": {"Микшер": ["Ноябрь"]}})
            self.plan({"2026-12-06": {"Микшер": ["Декабрь"]}}, month="2026-12")
            with self.registry._connection() as connection:
                before = [line for line in connection.iterdump() if "nav_hints" not in line]
            main = await self.press("rdy:month:sound", 2001)
            entry = next(button.callback_data for button in self.buttons(main)
                         if button.text == "📊 Сводка")
            shown = await self.press(entry, 2001)
            self.assertIn("График › Сводка", self.text(shown))
            self.assertIn("Ноябрь", self.text(shown))
            self.assertIn("Нагрузка", self.text(shown))
            following = next(button.callback_data for button in self.buttons(shown)
                             if button.text == "Дек 2026 →")
            shown = await self.press(following, 2001)
            self.assertIn("Декабрь", self.text(shown))
            self.assertNotIn("Ноябрь", self.text(shown))
            refresh = next(button.callback_data for button in self.buttons(shown)
                           if button.text == "🔄 Обновить")
            refreshed = await self.press(refresh, 2001)
            self.assertIn("Декабрь", self.text(refreshed))
            self.assertIn("rdy:month:sound:202612.0", [button.callback_data
                                                     for button in self.buttons(refreshed)])
            denied = await self.press(entry, 9999)
            self.assertIn("Недостаточно прав", denied.answer.await_args.args[0])
            self.context.load_upcoming_service_events.assert_not_awaited()
            self.context.load_service_task_assignments.assert_not_awaited()
            self.assertFalse(any(
                call.kwargs.get("chat_id", call.args[0] if call.args else None) == -10055
                for call in self.context.bot.send_message.await_args_list
            ))
            with self.registry._connection() as connection:
                after = [line for line in connection.iterdump() if "nav_hints" not in line]
            self.assertEqual(before, after)
        asyncio.run(run())

    def test_summary_big_graph_pages_keep_navigation_and_all_workload(self):
        async def run():
            names = [f"Участник {index:03d} " + "И" * 25 for index in range(120)]
            self.plan({"2026-11-15": {"Микшер": names}})
            shown = await self.press("rdy:summary:sound")
            texts = []
            for _ in range(30):
                texts.append(self.text(shown))
                buttons = self.buttons(shown)
                self.assertLessEqual(len(buttons), 7)
                self.assertIn("rdy:month:sound:202611.0", [button.callback_data for button in buttons])
                self.assertTrue(all(len(button.callback_data.encode()) <= 64 for button in buttons))
                self.assertLessEqual(visible_units(self.text(shown)), 4096)
                forward = next((button for button in buttons if button.text == "➡️ Далее"), None)
                if forward is None:
                    break
                shown = await self.press(forward.callback_data)
            self.assertGreater(len(texts), 1)
            text = "\n".join(texts)
            for name in names:
                self.assertIn(f"1 — {name}", text)
        asyncio.run(run())

    def test_summary_errors_and_empty_state_keep_graph_exit(self):
        async def run():
            empty = await self.press("rdy:summary:sound")
            self.assertIn("Графика на выбранный месяц пока нет", self.text(empty))
            self.assertIn("rdy:month:sound:202611.0", [button.callback_data for button in self.buttons(empty)])
            for value, error in (
                ("202611.bad", "Некорректная страница"),
                ("202702", "только за текущий и два следующих"),
                ("202611.1.2", "Некорректная страница"),
            ):
                rejected = await self.press(f"rdy:summary:sound:{value}")
                self.assertIn(error, rejected.answer.await_args.args[0])
            with patch.object(self.registry, "list_approved_schedule_plans",
                              side_effect=RuntimeError("test")):
                failed = await self.press("rdy:summary:sound")
            self.assertIn("Не удалось прочитать", self.text(failed))
            self.assertNotIn("пока нет", self.text(failed))
            self.assertIn("rdy:month:sound:202611.0", [button.callback_data for button in self.buttons(failed)])
        asyncio.run(run())

    def test_slow_summary_cannot_replace_newer_graph_screen(self):
        async def run():
            started, release = asyncio.Event(), asyncio.Event()

            async def delayed(function, *args, **kwargs):
                if kwargs.get("include_load"):
                    started.set()
                    await release.wait()
                return function(*args, **kwargs)

            with patch("bot.handlers.asyncio.to_thread", side_effect=delayed):
                slow = asyncio.create_task(self.press("rdy:summary:sound"))
                await started.wait()
                main = await self.press("rdy:month:sound")
                release.set()
                stale = await slow
            stale.message.answer.assert_not_awaited()
            self.assertIn("ЗВУК › График", self.text(main))
        asyncio.run(run())

    def test_summary_current_and_next_month_cross_year_boundary(self):
        self.now = self.now.replace(month=12)
        self.plan({"2027-01-03": {"Микшер": ["Январь"]}}, month="2027-01")

        async def run():
            shown = await self.press("rdy:summary:sound:202701")
            self.assertIn("январь 2027", self.text(shown))
            self.assertIn("Январь", self.text(shown))
        asyncio.run(run())

    def test_graph_database_error_is_not_an_empty_graph(self):
        async def run():
            with patch.object(self.registry, "get_schedule_plan", side_effect=RuntimeError("db")):
                shown = await self.press("rdy:month:sound")
            self.assertIn("Не удалось прочитать", self.text(shown))
            self.assertNotIn("пока нет", self.text(shown))
            self.context.debug_logger.exception.assert_called()
        asyncio.run(run())

    def test_disable_confirmation_rejects_foreign_stale_and_revoked(self):
        async def run():
            denied = await self.press("service:service_chat_disable:sound", 2001)
            self.assertIn("суперадминистратор", self.text(denied))
            shown = await self.press("service:service_chat_disable:sound")
            confirm = self.buttons(shown)[0].callback_data
            self.assertTrue(self.registry.get_service("sound")["enabled"])
            foreign = await self.press(confirm, 2001)
            self.assertIn("Недостаточно прав", foreign.answer.await_args.args[0])
            await self.press("service:service_setup:sound")
            stale = await self.press(confirm)
            self.assertIn("устарело", stale.answer.await_args.args[0])
            self.assertTrue(self.registry.get_service("sound")["enabled"])
            shown = await self.press("service:service_chat_disable:sound")
            confirm = self.buttons(shown)[0].callback_data
            await self.press(confirm)
            service = self.registry.get_service("sound")
            self.assertFalse(service["enabled"])
            self.assertEqual(service["group_chat_id"], -10055)
            repeat = await self.press(confirm)
            self.assertIn("устарело", repeat.answer.await_args.args[0])
            with self.assertRaises(PermissionError):
                self.registry.set_service_enabled(2001, "sound", False)
            with self.assertRaises(PermissionError):
                self.registry.set_group_chat(2001, "sound", -10055, enabled=False)
        asyncio.run(run())

    def test_settings_links_and_no_fake_chat_link(self):
        async def run():
            self.context.bot.get_chat = AsyncMock(return_value=SimpleNamespace(
                title="Чат <служения>", username="sound_chat", invite_link=None,
            ))
            shown = await self.press("service:service_setup:sound", 2001)
            self.assertIn('href="https://t.me/sound_chat"', self.text(shown))
            self.assertIn("Чат &lt;служения&gt;", self.text(shown))
            self.assertIn('href="tg://user?id=2001"', self.text(shown))
            self.assertNotIn("service:service_chat_disable:sound", [
                item.callback_data for item in self.buttons(shown)
            ])
            self.context.bot.get_chat.return_value.username = None
            shown = await self.press("service:service_setup:sound")
            self.assertNotIn("https://t.me/", self.text(shown))
            self.assertIn("Чат &lt;служения&gt;", self.text(shown))
        asyncio.run(run())

    def test_short_name_storage_limits_identity_and_restart(self):
        self.registry.set_responsible_contact(1001, "sound", "Микшер", "Полное А", 3001)
        self.registry.set_responsible_contact(1001, "sound", "Микшер", "Полное Б", 3002)
        self.plan({"2026-11-15": {"Микшер": ["Полное А", "Полное Б"]}})
        before = self.registry.get_schedule_plan("sound", "2026-11")
        for name in ("Полное А", "Полное Б"):
            self.registry.set_service_member_short_name(2001, "sound", name, "Имя")
        contacts = self.registry.list_responsible_contacts(1001, "sound")
        by_name = {(row["task"], row["name"]): row for row in contacts}
        self.assertIn("LINK:3001:", person_label("Микшер", "Полное А", by_name))
        self.assertIn("LINK:3002:", person_label("Микшер", "Полное Б", by_name))
        self.assertEqual(display_name(None, "Полное"), "Полное")
        self.assertEqual(
            self.registry.get_schedule_plan("sound", "2026-11"), before,
        )
        events = plan_events(before, self.registry.readiness_people("sound"))
        self.assertEqual(
            {item.name for event in events for item in event.assignments},
            {"Полное А", "Полное Б"},
        )
        people = self.registry.readiness_people("sound")
        published = plain_text(publication_text(
            self.registry.get_service("sound"), before, people,
        ))
        self.assertIn("Имя", published)
        self.assertNotIn("Полное А", published)
        exported = excel_text(self.registry, self.registry.get_service("sound"), before, people)
        self.assertIn("Полное А", exported)
        self.assertIn("Полное Б", exported)
        with self.assertRaises(PermissionError):
            self.registry.set_service_member_short_name(9999, "sound", "Полное А", "Имя")
        for invalid in ("И" * 33, "Строка\nдва", "\x00LINK"):
            with self.assertRaises(ValueError):
                self.registry.set_service_member_short_name(2001, "sound", "Полное А", invalid)
        self.registry.set_service_member_short_name(2001, "sound", "Полное А", "И" * 32)
        self.registry.initialize(1001, -10001)
        self.assertEqual(self.registry.service_display_names("sound")["Полное А"], "И" * 32)
        self.registry.set_service_member_short_name(2001, "sound", "Полное А", "  ")
        self.assertNotIn("Полное А", self.registry.service_display_names("sound"))
        self.registry.set_service_member_short_name(2001, "sound", "Полное А", "Имя")
        self.registry.set_service_member_short_name(2001, "sound", "Полное А", "")
        self.assertNotIn("Полное А", self.registry.service_display_names("sound"))

    def test_slow_chat_lookup_does_not_replace_a_newer_screen(self):
        async def run():
            started, release = asyncio.Event(), asyncio.Event()

            async def get_chat(chat_id):
                started.set()
                await release.wait()
                return SimpleNamespace(title="Чат", username=None, invite_link=None)

            self.context.bot.get_chat = get_chat
            old_request = asyncio.create_task(self.press("service:service_setup:sound"))
            await started.wait()
            current = await self.press("rdy:month:sound")
            release.set()
            old = await old_request
            old.message.answer.assert_not_awaited()
            self.assertIn("ЗВУК › График", self.text(current))
        asyncio.run(run())

    def test_short_name_for_unbound_member_does_not_create_a_contact(self):
        from bot.excel_parser import RosterMember
        self.registry.sync_service_rosters({
            "sound": [RosterMember("Полное имя", ("Микшер",))],
        })
        self.registry.set_service_member_short_name(2001, "sound", "Полное имя", "Подпись")
        self.plan({"2026-11-15": {"Микшер": ["Полное имя"]}})
        self.assertIn("Подпись", self.overview())
        self.assertNotIn("Полное имя", self.overview())
        self.assertEqual(self.registry.list_responsible_contacts(1001, "sound"), [])


if __name__ == "__main__":
    unittest.main()

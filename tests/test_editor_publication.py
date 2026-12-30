import unittest
from unittest.mock import AsyncMock, patch

from bot.editor_publication import Publications
from bot.schedule_editor import EditorConflict
from tests import test_schedule_editor as fixture


class PublicationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.case = fixture.ScheduleEditorTest()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.api = Publications()
        self.bot = AsyncMock()

    async def call(self, actor=fixture.ADMIN, **payload):
        return await self.api.handle(self.case.r, self.bot, actor, "sound", fixture.MONTH, payload)

    async def test_confirmation_is_one_use_and_bound_to_actor_and_preview(self):
        self.case.publish()
        data = dict(version=self.case.call()["version"], extra="Объявление")
        with patch("bot.schedule_plan.publish", new_callable=AsyncMock, return_value={}) as send:
            preview = await self.call(action="publication_preview", **data)
            self.assertIn("Объявление", preview["telegram"])
            send.assert_not_awaited()
            data.update(action="publication_send", confirmation=preview["confirmation"])
            for bad in (dict(actor=333), dict(extra="другой текст"), dict(confirmation="нет")):
                with self.assertRaises(ValueError):
                    await self.call(**{**data, **bad})
            await self.call(**data)
            with self.assertRaises(ValueError):
                await self.call(**data)
            send.assert_awaited_once()
            self.assertTrue(send.await_args.kwargs["approved_only"])

    async def test_cleanup_outside_lock_and_partial_failure_recovery(self):
        from bot.readiness import service_lock
        self.case.publish()
        version = self.case.call()["version"]
        result = await self.call(action="publication_preview", version=version)
        locks = []
        async def cleanup(*args):
            locks.append(service_lock("sound").locked())
            with self.case.r._connection() as db:
                db.execute("UPDATE services SET enabled=0 WHERE id='sound'")
            return False
        failure = {"pinned": False, "unsent_notice": "Новая смена", "former_fragments": ["private"]}
        with patch("bot.schedule_plan.publish", new_callable=AsyncMock, return_value=failure), patch(
            "bot.schedule_plan.cleanup_former_fragments", side_effect=cleanup,
        ) as clean:
            reply = await self.call(action="publication_send", version=version, confirmation=result["confirmation"])
        clean.assert_awaited_once()
        self.assertEqual(locks, [False])
        self.assertNotIn("private", str(reply))
        self.assertTrue(reply["attention"])
        self.assertTrue(reply["pin_failed"])
        self.assertEqual(reply["unsent_notice"], "Новая смена")
        with self.assertRaises(PermissionError):
            await self.call(action="publication_preview", version=version)

    async def test_revoked_editor_cannot_read_the_recovery_message(self):
        self.case.publish()
        version = self.case.call()["version"]
        result = await self.call(action="publication_preview", version=version)
        async def cleanup(*args):
            with self.case.r._connection() as db:
                db.execute("DELETE FROM super_admins WHERE telegram_id=?", (fixture.ADMIN,))
                db.execute("DELETE FROM service_admins WHERE telegram_id=?", (fixture.ADMIN,))
            return True
        failure = {"unsent_notice": "Новая смена", "former_fragments": ["private"]}
        with patch("bot.schedule_plan.publish", new_callable=AsyncMock, return_value=failure), patch(
            "bot.schedule_plan.cleanup_former_fragments", side_effect=cleanup,
        ), self.assertRaises(PermissionError):
            await self.call(action="publication_send", version=version, confirmation=result["confirmation"])

    async def test_preview_includes_both_channels_without_sending_or_leaking_ids(self):
        r = self.case.r
        r.redeem_max_link_code(r.issue_max_link_code(fixture.ADMIN, "sound"), -901, "Команда")
        self.case.publish()
        data = dict(action="publication_preview", extra="Заметка", version=self.case.call()["version"])
        with self.assertRaises(PermissionError):
            await self.call(actor=333, **data)
        preview = await self.call(**data)
        for channel in ("telegram", "max"):
            self.assertIn("Заметка", preview[channel])
        self.assertNotIn("-901", str(preview))
        self.assertNotIn("-10002", str(preview))
        self.assertFalse(self.bot.mock_calls)
        self.assertEqual(self.case.call()["version"], data["version"])

    async def test_png_rechecked_before_send(self):
        self.case.publish()
        self.case.r.set_schedule_publication_format(fixture.ADMIN, "sound", "png")
        version = self.case.call()["version"]
        with patch("bot.schedule_plan.plan_png", side_effect=[b"picture", b"changed"]):
            result = await self.call(action="publication_preview", version=version)
            self.assertIn("png", result)
            with self.assertRaises(EditorConflict):
                await self.call(action="publication_send", version=version, confirmation=result["confirmation"])
        self.assertFalse(self.bot.mock_calls)

    async def test_recreated_task_cannot_republish_old_approval_even_after_reload(self):
        from bot.identity_rehearsal import prepare_test_catalog
        registry = self.case.r
        task = "Повтор"
        registry.add_service_task(fixture.ADMIN, "sound", task)
        self.case.slots[fixture.ONE][task] = ["A"]
        self.case.draft()
        self.case.publish()
        prepare_test_catalog(registry)
        version = self.case.call()["version"]
        preview = await self.call(action="publication_preview", version=version)
        with registry._connection() as db:
            db.execute("DELETE FROM service_tasks WHERE service_id='sound' AND name=?", (task,))
        registry.add_service_task(fixture.ADMIN, "sound", task)
        with self.assertRaises(EditorConflict):
            await self.call(action="publication_send", version=version, confirmation=preview["confirmation"])
        state = self.case.call()
        self.assertEqual(state["approved"][fixture.ONE][task], ["A"])
        with self.assertRaisesRegex(ValueError, "прежняя задача"):
            await self.call(action="publication_preview", version=state["version"])
        self.assertFalse(self.bot.mock_calls)

    async def test_draft_and_stale_preview_cannot_send(self):
        with self.assertRaises(ValueError):
            await self.call(action="publication_preview", version=self.case.call()["version"])
        self.case.publish()
        version = self.case.call()["version"]
        preview = await self.call(action="publication_preview", version=version)
        self.case.r.set_group_chat(fixture.ADMIN, "sound", -10007, enabled=True)
        with self.assertRaises(EditorConflict):
            await self.call(action="publication_send", version=version, confirmation=preview["confirmation"])
        self.assertFalse(self.bot.mock_calls)

    async def test_one_time_heading_and_format_are_confirmed_for_both_channels(self):
        registry = self.case.r
        registry.redeem_max_link_code(registry.issue_max_link_code(fixture.ADMIN, "sound"), -901, "Команда")
        self.case.publish()
        state = self.case.call()
        view = dict(state["publication_view"], format="text", show_changes=False)
        data = dict(version=state["version"], view=view)
        first = await self.call(action="publication_preview", heading="initial", **data)
        second = await self.call(action="publication_preview", heading="updated", **data)
        for channel in ("telegram", "max"):
            self.assertNotEqual(first[channel].splitlines()[0], second[channel].splitlines()[0])
        send = dict(action="publication_send", confirmation=second["confirmation"], **data)
        with self.assertRaises(ValueError):
            await self.call(heading="initial", **send)
        with self.assertRaises(ValueError):
            await self.call(**{**send, "view": dict(view, format="png")}, heading="updated")
        with self.assertRaises(ValueError):
            await self.call(action="publication_preview", version=data["version"], view={"format": "bad"})
        self.assertFalse(self.bot.mock_calls)
        self.assertEqual(self.case.call(), state)
        with patch("bot.schedule_plan.publish", new_callable=AsyncMock, return_value={}) as publish:
            await self.call(heading="updated", **send)
            self.assertEqual(publish.await_args.args[2]["_publication_heading"], "updated")
            self.assertEqual(publish.await_args.kwargs["mode"], "text")
        self.assertEqual(self.case.call(), state)

    async def test_explicit_heading_signature_survives_partial_delivery(self):
        from bot import schedule_plan
        self.case.publish()
        state = self.case.call()
        data = dict(version=state["version"], heading="updated",
                    view=dict(state["publication_view"], format="text", update="new", show_changes=True))
        signatures = []
        for automatic in (False, True):
            with patch.object(schedule_plan, "publication_is_update", return_value=automatic), patch.object(
                schedule_plan, "publish", new_callable=AsyncMock, return_value={},
            ) as publish:
                preview = await self.call(action="publication_preview", **data)
                await self.call(action="publication_send", confirmation=preview["confirmation"], **data)
                service = publish.await_args.args[2]
                signatures.append(schedule_plan._publication_title_signature(service, fixture.MONTH, {}, ""))
        self.assertTrue(signatures[0])
        self.assertEqual(signatures[0], signatures[1])

    async def test_note_position_is_confirmed_and_shared_by_both_channels(self):
        registry = self.case.r
        registry.redeem_max_link_code(registry.issue_max_link_code(fixture.ADMIN, "sound"), -901, "Команда")
        self.case.publish()
        data = dict(version=self.case.call()["version"], extra="После графика <тест>")
        before = await self.call(action="publication_preview", **data)
        after = await self.call(action="publication_preview", extra_after=True, **data)
        for channel in ("telegram", "max"):
            self.assertFalse(before[channel].endswith(data["extra"]))
            self.assertTrue(after[channel].endswith(data["extra"]), after[channel])
            self.assertEqual(after[channel].count(data["extra"]), 1)
        send = dict(action="publication_send", confirmation=after["confirmation"], **data)
        with self.assertRaises(ValueError):
            await self.call(**send)
        self.assertFalse(self.bot.mock_calls)
        with patch("bot.schedule_plan.publish", new_callable=AsyncMock, return_value={}) as publish:
            await self.call(**send, extra_after=True)
            self.assertTrue(publish.await_args.kwargs["extra_after"])
            self.assertTrue(publish.await_args.kwargs["expected_text"].endswith(data["extra"]))

    async def test_footer_keeps_caption_when_refreshing_a_retained_image(self):
        registry = self.case.r
        registry.redeem_max_link_code(registry.issue_max_link_code(fixture.ADMIN, "sound"), -901, "Команда")
        self.case.publish()
        data = dict(version=self.case.call()["version"], extra="После графика", extra_after=True)
        with (patch("bot.schedule_plan.publication_modes", return_value=("text", "png")),
              patch("bot.schedule_plan.plan_png", return_value=b"image"),
              patch("bot.schedule_plan.publish", new_callable=AsyncMock, return_value={}) as publish):
            preview = await self.call(action="publication_preview", **data)
            for channel in ("telegram", "max"):
                self.assertEqual(preview[channel].count(data["extra"]), 2, preview[channel])
            await self.call(action="publication_send", confirmation=preview["confirmation"], **data)
            self.assertIn(data["extra"], publish.await_args.kwargs["expected_png_title"])
            self.assertTrue(publish.await_args.kwargs["expected_text"].endswith(data["extra"]))

    async def test_invalid_position_or_image_rejects_footer(self):
        self.case.publish()
        data = dict(action="publication_preview", extra="Заметка")
        with self.assertRaises(ValueError):
            await self.call(**data, version=self.case.call()["version"], extra_after="true")
        self.case.r.set_schedule_publication_format(fixture.ADMIN, "sound", "png")
        with self.assertRaises(ValueError):
            await self.call(**data, version=self.case.call()["version"], extra_after=True)
        self.assertFalse(self.bot.mock_calls)

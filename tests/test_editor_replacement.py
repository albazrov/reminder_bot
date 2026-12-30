import json
import tempfile
import unittest
from datetime import date, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bot import editor_replacement as api
from bot import replacement, together_approval
from bot.excel_parser import RosterMember
from bot.schedule_editor import EditorConflict, execute
from bot.service_registry import ServiceRegistry, StaleTogetherConfirmation


ADMIN, SERVICE, MONTH = 1001, "kitchen", "2027-01"
HEAD, TEAM, DUTY = "старший", "в смене", "Скатерти"
FIRST, SECOND = "2027-01-03", "2027-01-10"


class EditorReplacementTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.r = ServiceRegistry(Path(directory.name) / "registry.sqlite3")
        self.r.initialize(ADMIN, -10001)
        self.r.set_group_chat(ADMIN, SERVICE, -10002, enabled=True)
        self.r.add_service_task(ADMIN, SERVICE, DUTY)
        for index, name in enumerate("ABCD", 91827360):
            self.r.bind_service_member(ADMIN, SERVICE, name, index, tasks=[HEAD, TEAM, DUTY])
        self.r.web_context = SimpleNamespace(admin_id=ADMIN, timezone=timezone.utc,
                                             load_upcoming_service_events=AsyncMock(), cancel_replacement_close=Mock())
        self.bot = AsyncMock()
        self.api = api.Replacements()
        clock = patch.object(api, "_today", return_value=date(2027, 1, 1))
        self.today = clock.start()
        self.addCleanup(clock.stop)
        delivery = patch.object(replacement, "refresh_admin_reports", AsyncMock(return_value=True))
        delivery.start()
        self.addCleanup(delivery.stop)
        self.approve()

    def approve(self, linked=False, *, mode="required"):
        if linked:
            self.r.set_task_dependency(ADMIN, SERVICE, DUTY, [HEAD], mode=mode)
        slots = {FIRST: {HEAD: ["A"], TEAM: ["C"]}, SECOND: {HEAD: ["B"], TEAM: ["C"]}}
        if linked:
            slots[FIRST][DUTY] = ["A"]
            slots[SECOND][DUTY] = ["B"]
        self.r.save_schedule_draft(SERVICE, MONTH, run_id=None, dates=list(slots), tasks=self.r.plan_tasks(SERVICE),
                                   slots=slots, last_served={})
        warnings = self.r.task_assignment_warnings(SERVICE, slots, complete=True, month=MONTH)
        self.r.approve_schedule_plan(ADMIN, SERVICE, MONTH, slots, chat_id=None, message_id=None,
                                     acknowledged_warnings=warnings)
        self.version = self.load()["version"]

    def load(self):
        return execute(self.r, ADMIN, SERVICE, MONTH, {"action": "load"})

    async def call(self, action, actor=ADMIN, sid=SERVICE, month=MONTH, **fields):
        return await self.api.handle(self.r, self.bot, actor, sid, month,
                                     {"action": "replacement_" + action, "version": self.version, **fields})

    async def choice(self, old="A", new="B", actor=ADMIN):
        data = await self.call("options", actor=actor)
        slot = next(s for s in data["slots"] if s["name"] == old and s["task"] == HEAD)
        candidate = next(c for c in slot["candidates"] if c["name"] == new)
        return slot, candidate

    async def preview(self, old="A", new="B", actor=ADMIN):
        slot, person = await self.choice(old, new, actor)
        return (await self.call("preview", actor=actor, slot=slot["key"], candidate=person["key"]))["options"]

    async def test_real_exchange_and_related_duty_commit_once(self):
        self.approve(linked=True)
        original = self.r.get_schedule_plan(SERVICE, MONTH)
        self.r.on_change = Mock()
        slot, person = await self.choice()
        self.assertEqual(person["load"], 1)
        self.assertEqual(person["dates"], [SECOND])
        self.assertTrue(next(c["busy"] for c in slot["candidates"] if c["name"] == "C"))
        options = await self.preview()
        for result in (slot, options):
            self.assertNotIn("9182736", json.dumps(result))
            self.assertNotIn("-10002", json.dumps(result))
        self.bot.send_message.assert_not_awaited()
        self.r.on_change.assert_not_called()
        self.r.web_context.load_upcoming_service_events.assert_not_awaited()
        self.assertEqual(self.r.get_schedule_plan(SERVICE, MONTH), original)
        swap = [o for o in options if o["swap_date"] == SECOND]
        self.assertIsNotNone(swap[0]["error"])
        self.assertIsNone(swap[0]["token"])
        self.assertEqual(swap[1]["duty"], DUTY)
        self.assertTrue(swap[1]["duty_changed"])
        self.assertEqual(len(swap[1]["changes"]), 4)
        token = swap[1]["token"]
        self.assertEqual(await self.call("commit", token=token), {"saved": True})
        for day, name in [(FIRST, "B"), (SECOND, "A")]:
            self.assertEqual(self.r.effective_assignments(SERVICE, day), {HEAD: [name], TEAM: ["C"], DUTY: [name]})
        self.assertEqual(self.r.get_schedule_plan(SERVICE, MONTH)["slots"], original["slots"])
        self.assertNotEqual(self.version, self.load()["version"])
        sent = self.bot.send_message.await_count
        self.assertGreater(sent, 0)
        with self.assertRaises(EditorConflict):
            await self.call("commit", token=token)
        self.assertEqual(self.bot.send_message.await_count, sent)

    async def test_preferred_link_warns_for_changes_to_either_side(self):
        self.approve(linked=True, mode="preferred")
        slots = (await self.call("options"))["slots"]
        for task in (HEAD, DUTY):
            with self.subTest(task=task):
                slot = next(s for s in slots if s["day"] == FIRST and s["task"] == task)
                candidate = next(c for c in slot["candidates"] if c["name"] == "D")
                options = (await self.call("preview", slot=slot["key"], candidate=candidate["key"]))["options"]
                self.assertIsNotNone(options[0]["token"])
                self.assertTrue(any("разные люди" in w or "желательная" in w for w in options[0]["warnings"]))
                if task == HEAD:
                    self.assertTrue(options[1]["duty_changed"])
                    self.assertFalse(options[1]["warnings"])
        self.assertFalse(self.r.list_replacements(SERVICE, FIRST))
        self.bot.send_message.assert_not_awaited()

    async def test_one_date_change_retains_draft_and_can_be_replaced_again(self):
        options = await self.preview(new="D")
        self.assertEqual(len(options), 1)
        self.assertEqual(options[0]["changes"], [{"day": FIRST, "task": HEAD, "period": None,
                                                  "old_name": "A", "new_name": "D"}])
        await self.call("commit", token=options[0]["token"])
        self.assertEqual(self.r.effective_assignments(SERVICE, FIRST)[HEAD], ["D"])
        self.version = self.load()["version"]
        again = await self.preview(old="D", new="B")
        self.assertEqual(again[0]["changes"][0]["old_name"], "D")
        await self.call("commit", token=again[0]["token"])
        self.assertEqual(self.r.effective_assignments(SERVICE, FIRST)[HEAD], ["B"])

    async def test_capability_is_actor_service_month_and_version_bound(self):
        self.r.add_service_admin(ADMIN, SERVICE, 2002)
        token = (await self.preview(actor=2002))[0]["token"]
        for fields in ({"actor": ADMIN}, {"actor": 2002, "month": "2027-02"},
                       {"actor": 2002, "sid": "sound"}, {"actor": 2002, "version": "old"}):
            with self.assertRaises(EditorConflict):
                await self.call("commit", token=token, **fields)
        self.r.remove_service_admin(ADMIN, SERVICE, 2002)
        with self.assertRaises(PermissionError):
            await self.call("commit", token=token, actor=2002)
        self.assertFalse(self.r.list_replacements(SERVICE, FIRST))
        self.bot.send_message.assert_not_awaited()

    async def test_service_disabled_after_confirmation_cannot_write_or_queue_notices(self):
        self.r.add_service_admin(ADMIN, SERVICE, 2002)
        token = (await self.preview(new="D", actor=2002))[0]["token"]
        write = self.r.set_replacement_batch

        def disable_then_write(*args, **kwargs):
            # A second admin commits the change after the web confirmation,
            # immediately before the replacement takes its SQLite write lock.
            self.r.set_service_enabled(ADMIN, SERVICE, False)
            return write(*args, **kwargs)

        with patch.object(self.r, "set_replacement_batch", side_effect=disable_then_write) as attempt:
            with self.assertRaises(PermissionError):
                await self.call("commit", token=token, actor=2002)
        attempt.assert_called_once()
        self.assertFalse(self.r.get_service(SERVICE)["enabled"])
        self.assertEqual(self.r.effective_assignments(SERVICE, FIRST)[HEAD], ["A"])
        self.assertFalse(self.r.list_replacements(SERVICE, FIRST))
        self.assertFalse(self.r.pending_replacement_notices())
        self.bot.send_message.assert_not_awaited()

    async def test_departed_excel_members_are_not_candidates_but_manual_members_remain(self):
        from bot.identity_rehearsal import prepare_test_catalog

        prepare_test_catalog(self.r)
        self.r.sync_service_rosters({SERVICE: [RosterMember(name, (HEAD,)) for name in "EFG"]})
        self.r.bind_service_member(ADMIN, SERVICE, "F", 406)
        self.r.bind_service_member(ADMIN, SERVICE, "G", 407)
        self.r.set_service_member_tasks(ADMIN, SERVICE, "G", [HEAD])
        self.version = self.load()["version"]
        old_slot, departing = await self.choice(new="F")
        self.r.sync_service_rosters({SERVICE: []})
        with self.assertRaises(EditorConflict):
            await self.call("preview", slot=old_slot["key"], candidate=departing["key"])
        self.version = self.load()["version"]
        people = {p["name"]: p for p in self.r.readiness_people(SERVICE)}
        for name in "EF":
            self.assertFalse(people[name]["in_roster"])
            self.assertIn(HEAD, people[name]["tasks"])
        slot, _ = await self.choice(new="D")
        candidates = {c["name"] for c in slot["candidates"]}
        self.assertFalse(candidates.intersection("EF"))
        self.assertTrue({"D", "G"} <= candidates)
        option, = await self.preview(new="G")
        self.assertEqual(await self.call("commit", token=option["token"]), {"saved": True})
        self.assertEqual(self.r.effective_assignments(SERVICE, FIRST)[HEAD], ["G"])

    async def test_departed_assignee_can_be_replaced_but_cannot_take_a_return_shift(self):
        from bot.identity_rehearsal import prepare_test_catalog

        prepare_test_catalog(self.r)
        self.r.sync_service_rosters({SERVICE: [RosterMember("E", (HEAD,))]})
        self.r.bind_service_member(ADMIN, SERVICE, "E", 405)
        slots = {FIRST: {HEAD: ["E"], TEAM: ["C"]}, SECOND: {HEAD: ["B"], TEAM: ["C"]}}
        self.r.save_schedule_draft(SERVICE, MONTH, run_id=None, dates=list(slots), tasks=self.r.plan_tasks(SERVICE),
                                   slots=slots, last_served={})
        self.r.approve_schedule_plan(ADMIN, SERVICE, MONTH, slots, chat_id=None, message_id=None)
        self.r.sync_service_rosters({SERVICE: []})
        self.version = self.load()["version"]
        direct, swap = await self.preview(old="E", new="B")
        self.assertEqual(swap["swap_date"], SECOND)
        self.assertTrue(swap["error"])
        self.assertIsNone(swap["token"])
        self.assertEqual(await self.call("commit", token=direct["token"]), {"saved": True})
        self.assertEqual(self.r.effective_assignments(SERVICE, FIRST)[HEAD], ["B"])
        self.assertEqual(self.r.effective_assignments(SERVICE, SECOND)[HEAD], ["B"])

    async def test_departure_after_confirmation_before_write_prevents_assignment_and_notices(self):
        from bot.identity_rehearsal import prepare_test_catalog

        prepare_test_catalog(self.r)
        self.r.sync_service_rosters({SERVICE: [RosterMember("E", (HEAD,))]})
        self.r.bind_service_member(ADMIN, SERVICE, "E", 405)
        self.version = self.load()["version"]
        option, = await self.preview(new="E")
        write = self.r.set_replacement_batch

        def leave_then_write(*args, **kwargs):
            self.r.sync_service_rosters({SERVICE: []})
            return write(*args, **kwargs)

        with patch.object(self.r, "set_replacement_batch", side_effect=leave_then_write) as attempt:
            with self.assertRaises(EditorConflict):
                await self.call("commit", token=option["token"])
        attempt.assert_called_once()
        self.assertFalse(self.r.list_replacements(SERVICE, FIRST))
        self.assertFalse(self.r.pending_replacement_notices())
        self.bot.send_message.assert_not_awaited()

    async def test_unlinked_namesake_returning_before_write_invalidates_the_confirmation(self):
        from bot.identity_rehearsal import prepare_test_catalog
        prepare_test_catalog(self.r)
        roster = [RosterMember("E", (HEAD,))]
        self.r.sync_service_rosters({SERVICE: roster})
        self.version = self.load()["version"]
        token = (await self.preview(new="E"))[0]["token"]
        write = self.r.set_replacement_batch

        def rejoin_then_write(*args, **kwargs):
            before = self.r.readiness_people(SERVICE)
            self.r.sync_service_rosters({SERVICE: []})
            self.r.sync_service_rosters({SERVICE: roster})
            self.assertEqual(self.r.readiness_people(SERVICE), before)
            self.assertNotEqual(self.load()["version"], self.version)
            return write(*args, **kwargs)

        with patch.object(self.r, "set_replacement_batch", side_effect=rejoin_then_write) as attempt:
            with self.assertRaises(EditorConflict):
                await self.call("commit", token=token)
        attempt.assert_called_once()
        self.assertFalse(self.r.list_replacements(SERVICE, FIRST))
        self.assertFalse(self.r.pending_replacement_notices())
        self.bot.send_message.assert_not_awaited()

    async def test_expired_replayed_and_forged_requests_never_write(self):
        token = (await self.preview())[0]["token"]
        with patch.object(api, "time") as clock:
            clock.monotonic.return_value = float("inf")
            with self.assertRaises(EditorConflict):
                await self.call("commit", token=token)
        with self.assertRaises(EditorConflict):
            await self.call("commit", token=token)
        with self.assertRaises(EditorConflict):
            await self.call("preview", slot="forged", candidate="p0")
        with self.assertRaises(ValueError):
            await self.call("commit", token=token, substitute={"telegram_id": 123})
        with self.assertRaises(ValueError):
            await self.call("options", operations=[{"op": "remove"}])
        with self.assertRaises(PermissionError):
            await self.call("options", actor=9234)
        self.assertFalse(self.r.list_replacements(SERVICE, FIRST))
        self.bot.send_message.assert_not_awaited()

    async def test_workload_resolves_approved_alias_on_another_day(self):
        self.r.bind_service_member(ADMIN, SERVICE, "B-old", 91827361, tasks=[HEAD])
        slots = {FIRST: {HEAD: ["A"]}, SECOND: {HEAD: ["B-old"]}}
        self.r.save_schedule_draft(SERVICE, MONTH, run_id=None, dates=list(slots), tasks=self.r.plan_tasks(SERVICE),
                                   slots=slots, last_served={})
        self.r.approve_schedule_plan(ADMIN, SERVICE, MONTH, slots, chat_id=None, message_id=None)
        self.version = self.load()["version"]
        _, candidate = await self.choice()
        self.assertEqual(candidate["load"], 1)
        self.assertFalse(candidate["busy"])

    async def test_shift_from_previous_month_counts_for_load_but_is_not_a_swap_target(self):
        self.r.set_service_member_day(ADMIN, SERVICE, "B", 6)
        slots = {"2026-12-27": {TEAM: ["B"]}}
        self.r.save_schedule_draft(SERVICE, "2026-12", run_id=None, dates=list(slots),
                                   tasks=self.r.plan_tasks(SERVICE), slots=slots, last_served={})
        self.r.approve_schedule_plan(ADMIN, SERVICE, "2026-12", slots, chat_id=None, message_id=None)
        self.r.set_service_member_day(ADMIN, SERVICE, "B", None)
        self.r.set_service_member_day(ADMIN, SERVICE, "A", -1)
        self.approve()
        slot, candidate = await self.choice()
        self.assertEqual(slot["day"], "2027-01-02")
        self.assertTrue(candidate["busy"])
        self.assertEqual(candidate["load"], 2)
        self.assertEqual(candidate["dates"], [SECOND])

    def test_both_writers_reject_changed_approval_even_without_pairs(self):
        stamps = {MONTH: self.r.get_schedule_plan(SERVICE, MONTH)["approved_at"]}
        self.approve()
        with self.assertRaises(StaleTogetherConfirmation):
            self.r.set_replacement(SERVICE, FIRST, HEAD, "A", "B", 91827361, "", "admin", ADMIN,
                                   expected_approvals=stamps)
        with self.assertRaises(StaleTogetherConfirmation):
            self.r.set_replacement_batch(SERVICE, [], actor_id=ADMIN, expected_approvals=stamps)
        self.assertEqual(self.r.effective_assignments(SERVICE, FIRST)[HEAD], ["A"])

    async def test_real_dates_cross_month_and_expire_at_midnight(self):
        self.r.set_service_member_day(ADMIN, SERVICE, "A", -3)
        self.approve()
        self.today.return_value = date(2026, 12, 31)
        slot, candidate = await self.choice()
        self.assertEqual(slot["day"], "2026-12-31")
        token = (await self.preview())[0]["token"]
        self.today.return_value = date(2027, 1, 1)
        data = await self.call("options")
        self.assertNotIn(slot["key"], [s["key"] for s in data["slots"]])
        with self.assertRaises(EditorConflict):
            await self.call("preview", slot=slot["key"], candidate=candidate["key"])
        with self.assertRaises(EditorConflict):
            await self.call("commit", token=token)
        self.bot.send_message.assert_not_awaited()

    async def test_range_period_and_fixed_personal_day_are_distinct(self):
        sid = "office_cleaning"
        self.r.set_service_enabled(ADMIN, sid, True)
        self.r.sync_service_rosters({sid: [RosterMember(name, ()) for name in "XYZ"]})
        self.r.set_service_member_day(ADMIN, sid, "X", -3)
        task = self.r.get_service(sid)["name"]
        slots = {SECOND: {task: ["X", "Y"]}}
        self.r.save_schedule_draft(sid, MONTH, run_id=None, dates=[SECOND], slots=slots, last_served={},
                                   tasks=[{"name": task, "needed": 1, "max": 2, "window": [-1, 1], "default_day": -1}])
        self.r.approve_schedule_plan(ADMIN, sid, MONTH, slots, chat_id=None, message_id=None)
        self.version = execute(self.r, ADMIN, sid, MONTH, {"action": "load"})["version"]
        result = await self.call("options", sid=sid)
        self.assertEqual([(s["day"], s["period"]) for s in result["slots"]],
                         [("2027-01-07", None), ("2027-01-09", "09.01–11.01")])
        flex = result["slots"][1]
        candidate = next(p for p in flex["candidates"] if p["name"] == "Z")
        preview = await self.call("preview", sid=sid, slot=flex["key"], candidate=candidate["key"])
        self.assertEqual(preview["options"][0]["changes"][0]["period"], "09.01–11.01")

    async def test_empty_approved_month_and_conflicting_candidates(self):
        self.version = execute(self.r, ADMIN, SERVICE, "2027-02", {"action": "load"})["version"]
        self.assertEqual((await self.call("options", month="2027-02"))["slots"], [])
        with self.r._connection() as db:
            db.execute("INSERT INTO responsible_contacts(service_id,task,name,telegram_id,updated_by,updated_at) "
                       "VALUES (?,?,?,?,?,CURRENT_TIMESTAMP)", (SERVICE, HEAD, "B", 91234567, ADMIN))
        self.version = self.load()["version"]
        options = await self.call("options")
        slot = next(s for s in options["slots"] if s["day"] == FIRST and s["name"] == "A")
        self.assertNotIn("B", [c["name"] for c in slot["candidates"]])
        self.assertNotIn("91234567", json.dumps(options))

    async def test_editor_and_together_revisions_are_rechecked_before_notifications(self):
        token = (await self.preview())[0]["token"]
        self.r.set_readiness_settings(ADMIN, SERVICE, reverse_poll=True)
        with self.assertRaises(EditorConflict):
            await self.call("commit", token=token)
        self.version = self.load()["version"]
        approval = together_approval.TogetherApproval(("Даты не совпадут.",), {})
        with patch.object(together_approval, "check_replacements", return_value=approval):
            option = (await self.preview())[0]
            self.assertTrue(option["together"])
            self.assertIn("Даты не совпадут.", option["warnings"])
        with self.assertRaises(EditorConflict):
            await self.call("commit", token=option["token"])
        self.assertFalse(self.r.list_replacements(SERVICE, FIRST))
        self.bot.send_message.assert_not_awaited()

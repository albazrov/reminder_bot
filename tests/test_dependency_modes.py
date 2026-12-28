import asyncio
import logging
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import date, timezone
from pathlib import Path
from unittest.mock import patch

from bot import readiness, schedule_plan
from bot.excel_parser import RosterMember
from bot.member_together import coordinate
from bot.schedule_planner import PlanInput, _build_plan, build_plan
from bot.service_registry import ServiceRegistry, StaleDraftRefresh
from bot.services import task_day_key
from bot.task_rules import AssignmentWarnings, dependency_modes, dependent_tasks


HEAD, TEAM, DUTY = "старший", "в смене", "Скатерти"
DAY = date(2027, 1, 3)


class DependencyModePlannerTest(unittest.TestCase):
    def data(self, tasks):
        return PlanInput(
            dates=(DAY,), needed={TEAM: 1, DUTY: 1},
            tasks={name: frozenset(values) for name, values in tasks.items()},
            free={name: frozenset({DAY}) for name in tasks},
            dependencies={DUTY: (TEAM,)}, dependency_modes={DUTY: "preferred"},
        )

    def test_prefers_team_and_falls_back_only_with_permission_and_availability(self):
        data = self.data({"A": [TEAM, DUTY], "B": [DUTY], "C": [TEAM]})
        selected = build_plan(data)
        self.assertEqual(selected.slots[DAY, DUTY], ["A"])
        self.assertEqual(selected.load(), {"A": 1})
        data = replace(data, unavailable={"A": frozenset({(DAY, DUTY)})})
        self.assertEqual(build_plan(data).slots[DAY, DUTY], ["B"])
        for modes in ({DUTY: "required"}, {}):
            self.assertEqual(build_plan(replace(data, dependency_modes=modes)).slots[DAY, DUTY], [])
        blocked = replace(data, unavailable={**data.unavailable, "B": frozenset({DAY})})
        self.assertEqual(build_plan(blocked).slots[DAY, DUTY], [])

    def test_preferred_balances_a_silent_specialist_before_repeating_the_pair(self):
        dates = tuple(date(2027, 1, day) for day in (3, 10, 17, 24, 31))
        data = self.data({"A": [TEAM, DUTY], "B": [DUTY], "C": [TEAM]})
        data = replace(
            data, dates=dates, free={p: frozenset(dates) for p in data.tasks},
            limits={p: (1, 3) for p in data.tasks}, answer_order={"A": 0, "C": 1},
            bundles={"A": frozenset({TEAM, DUTY})},
        )
        plan = build_plan(data)
        self.assertFalse(plan.gaps())
        self.assertIn("B", plan.load())
        self.assertLessEqual(max(plan.load().values()), 3)
        for modes in ({DUTY: "required"}, {}):
            strict = build_plan(replace(data, dependency_modes=modes))
            self.assertNotIn("B", strict.load())
            self.assertFalse(strict.gaps())
        reserve = build_plan(replace(data, reluctant=frozenset({"B"})))
        self.assertNotIn("B", reserve.load())

    def test_preferred_weighs_interval_against_minimum_across_months(self):
        data = self.data({"A": [DUTY], "B": [TEAM, DUTY]})
        for previous, expected in ((27, "B"), (20, "A")):
            with self.subTest(previous=previous):
                plan = build_plan(replace(
                    data, last_served={"A": date(2026, 12, previous)},
                    limits={"A": (1, 2)},
                ))
                self.assertEqual(plan.covered_required(), 2)
                self.assertEqual(plan.slots[DAY, TEAM], ["B"])
                self.assertEqual(plan.slots[DAY, DUTY], [expected])

    def test_preferred_keeps_pair_when_separating_would_leave_a_gap(self):
        data = self.data({"A": [TEAM, DUTY], "B": [DUTY, "Other"]})
        data = replace(data, needed={**data.needed, "Other": 1},
                       limits={"B": (1, 2)})
        plan = build_plan(data)
        self.assertFalse(plan.gaps())
        self.assertEqual(plan.slots[DAY, DUTY], ["A"])

    def test_preferred_does_not_expand_a_bundle_beyond_original_availability(self):
        monday = date(2027, 1, 4)
        data = self.data({"R": [TEAM], "Q": ["X", DUTY], "P": ["X", "Y"]})
        data = replace(
            data, needed={**data.needed, "X": 1, "Y": 1},
            bundles={"P": frozenset({"X", "Y"})},
            availability={"P": frozenset({monday}), "Q": frozenset({DAY}),
                          "R": frozenset({DAY})},
            slot_dates={(DAY, "Y", "P"): monday},
        )
        plan = build_plan(data)
        self.assertEqual(plan.slots[DAY, "X"], ["Q"])
        self.assertEqual(plan.slots[DAY, "Y"], ["P"])
        self.assertEqual(plan.slots[DAY, DUTY], [])

    def test_preferred_extras_use_actual_days_and_respect_monthly_capacity(self):
        data = self.data({"A": [TEAM, DUTY], "B": ["X"], "C": ["Y"], "P": ["X", "Y"]})
        data = replace(
            data, needed={**data.needed, "X": 1, "Y": 1}, extra={"X": 1, "Y": 1},
            slot_dates={(DAY, "Y", p): date(2027, 1, 4) for p in ("C", "P")},
        )
        plan = build_plan(data)
        self.assertEqual(plan.covered(), 6)
        self.assertEqual(plan.load()["P"], 2)
        for restricted in (replace(data, slot_dates={}), replace(data, limits={"P": (0, 1)})):
            plan = build_plan(restricted)
            self.assertEqual(plan.covered(), 5)
            self.assertEqual(plan.load()["P"], 1)

    def test_extra_preserves_anchor_fallback_but_not_duty_fallback(self):
        earlier = date(2027, 1, 2)
        for linked, marked, expected in (
            ((TEAM, "X"), TEAM, ["B", "P"]),
            ((DUTY, "X"), DUTY, ["B"]),
            ((TEAM, DUTY, "X"), TEAM, ["B", "P"]),
            ((TEAM, DUTY, "X"), DUTY, ["B"]),
        ):
            with self.subTest(linked=linked, marked=marked):
                data = self.data({"A": [TEAM, DUTY], "B": ["X"], "P": linked})
                data = replace(
                    data, needed={**data.needed, "X": 1}, extra={"X": 1},
                    slot_dates={(DAY, "X", p): earlier for p in ("B", "P")},
                    availability={"A": frozenset({DAY}), "P": frozenset({(DAY, marked)})},
                    bundles={"P": frozenset(linked)}, limits={"B": (1, 1)},
                )
                plan = build_plan(data)
                self.assertEqual(plan.slots[DAY, "X"], expected)
                self.assertEqual(plan.slots[DAY, DUTY], ["A"])

    def test_prefilled_combined_duty_uses_anchor_cost_once_for_extra_seats(self):
        later = date(2027, 1, 17)
        both = frozenset({DAY, later})
        data = self.data({"A": [TEAM, DUTY], "B": [TEAM, "Other"],
                          "C": [TEAM, DUTY], "D": ["Other"]})
        data = replace(
            data, dates=(DAY, later), needed={**data.needed, "Other": 1},
            extra={TEAM: 1}, task_difficulty={DUTY: 2},
            free={"A": both, "B": both, "C": frozenset({later}), "D": frozenset({later})},
        )
        expected = _build_plan(data)
        required = _build_plan(replace(data, extra={}))
        self.assertEqual(expected.slots[later, TEAM], ["A", "C"])
        self.assertEqual(_build_plan(data, prefilled=required).slots, expected.slots)

    def test_preferred_breaks_equal_month_scores_by_combined_assignments(self):
        later = date(2027, 1, 10)
        both = frozenset({DAY, later})
        data = self.data({"A": [TEAM, DUTY], "B": [DUTY], "C": [DUTY]})
        data = replace(data, dates=(DAY, later), free={"A": both, "B": both, "C": frozenset({later})},
                       limits={"A": (1, 2), "C": (1, 1)})
        plan = build_plan(data)
        self.assertEqual(plan.slots[DAY, DUTY], ["A"])
        self.assertEqual(plan.slots[later, DUTY], ["C"])

    def test_extra_seat_respects_adjacent_weeks_after_duty_balancing(self):
        dates = tuple(date(2027, 1, day) for day in (3, 10, 17, 24, 31))
        data = self.data({
            "A": [TEAM], "B": ["Other"], "C": [TEAM, DUTY],
            "D": [TEAM, DUTY, "Other"], "E": [TEAM, DUTY],
        })
        data = replace(
            data, dates=dates, needed={**data.needed, "Other": 1}, extra={TEAM: 1},
            limits={p: (1, 3) for p in data.tasks},
            free={"A": frozenset((dates[1], *dates[3:])), "B": frozenset(dates),
                  "C": frozenset(dates[1:]), "D": frozenset(dates[:3]), "E": frozenset(dates)},
        )
        plan = build_plan(data)
        self.assertFalse(plan.gaps())
        for week in dates:
            team = plan.slots[week, TEAM]
            if len(team) > 1:
                self.assertTrue(any(
                    not any(p in people and abs((day - week).days) <= 7
                            for (day, role), people in plan.slots.items()
                            if (day, role) != (week, TEAM))
                    for p in team
                ))

    def test_fallback_does_not_double_book_or_lose_to_optional_seat(self):
        data = self.data({"A": [TEAM], "B": ["Other", DUTY], "C": ["Other", DUTY]})
        data = replace(data, needed={**data.needed, "Other": 1}, extra={"Other": 1})
        plan = build_plan(data)
        self.assertFalse(plan.gaps())
        self.assertEqual(len(plan.slots[DAY, "Other"]), 1)
        self.assertEqual(plan.load(), {"A": 1, "B": 1, "C": 1})
        self.assertNotEqual(plan.slots[DAY, "Other"], plan.slots[DAY, DUTY])
        blocked = replace(data, free={**data.free, "C": frozenset()})
        self.assertEqual(build_plan(blocked).slots[DAY, DUTY], [])

    def test_pair_can_include_a_duty_only_person(self):
        data = self.data({"A": [TEAM], "B": [DUTY]})
        plans, failures = coordinate(
            {"K": build_plan(data)}, {"K": data}, [(("K", "A"), ("K", "B"))],
        )
        self.assertFalse(failures)
        self.assertEqual(plans["K"].slots, {(DAY, TEAM): ["A"], (DAY, DUTY): ["B"]})

    def test_only_fallback_candidate_can_be_freed_by_reassigning_another_role(self):
        data = self.data({"A": [TEAM], "B": ["Other", DUTY], "C": ["Other"]})
        data = replace(data, needed={**data.needed, "Other": 1})
        plan = build_plan(data)
        self.assertEqual(plan.slots[DAY, "Other"], ["C"])
        self.assertEqual(plan.slots[DAY, DUTY], ["B"])


class DependencyModeRegistryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "registry.sqlite3"
        self.registry = ServiceRegistry(self.path)
        self.registry.initialize(1001, -10001)
        self.registry.set_service_task_enabled(1001, "kitchen", "пироги", False)
        self.registry.add_service_task(1001, "kitchen", DUTY)
        self.registry.sync_service_rosters({"kitchen": [
            RosterMember("A", (HEAD,)), RosterMember("B", (TEAM,)),
            RosterMember("C", (DUTY,)),
        ]})
        self.run_data = schedule_plan.free_run("kitchen", 2099, 1)
        self.slots = {
            day: {HEAD: ["A"], TEAM: ["B"], DUTY: ["C"]}
            for day in self.run_data["dates"]
        }

    def set_mode(self, mode, **kwargs):
        self.registry.set_task_dependency(
            1001, "kitchen", DUTY, [HEAD, TEAM], mode=mode, **kwargs,
        )

    def approve_editor_exceptions(self, *, first_team="A", namesake=False):
        from bot import schedule_editor

        reg = self.registry
        reg.set_group_chat(1001, "kitchen", -1005555, enabled=True)
        self.set_mode("required")
        for key, account, tasks in (("A", 501, [HEAD]), ("B", 502, [TEAM]),
                                    ("C", 503, [DUTY, TEAM]), ("D", 504, [HEAD])):
            reg.bind_service_member(1001, "kitchen", key, account, tasks=tasks)
        first = next(iter(self.slots))
        slots = {day: {HEAD: ["A"], TEAM: ["C"], DUTY: ["C"]} for day in self.slots}
        slots[first] = {HEAD: ["A"], TEAM: [first_team], DUTY: ["B"]}
        if namesake:
            with reg._connection() as db:
                reg._write_contact(db, 1001, "kitchen", DUTY, "B", 505, "")
            slots[first] = {HEAD: ["A"], TEAM: ["B · 502"], DUTY: ["B · 502"]}
            reg.set_service_task_enabled(1001, "kitchen", "пироги", True)
            reg.bind_service_member(1001, "kitchen", "E", 506, tasks=["пироги"])
            slots[first]["пироги"] = ["E"]
        reg.save_schedule_draft(
            "kitchen", "2099-01", run_id=None, dates=list(slots), tasks=reg.plan_tasks("kitchen"),
            slots=slots, last_served={},
        )
        draft = schedule_editor.execute(reg, 1001, "kitchen", "2099-01", {"action": "load"})
        schedule_editor.execute(reg, 1001, "kitchen", "2099-01", {
            "action": "approve", "version": draft["version"], "acknowledged_warnings": draft["warnings"],
        })
        return reg.get_schedule_plan("kitchen", "2099-01")

    def test_reviewed_change_keeps_approved_exception_for_unrelated_replacement(self):
        from bot import team_binding
        from bot.identity_rehearsal import prepare_test_catalog

        reg = self.registry
        plan = self.approve_editor_exceptions(first_team="B")
        prepare_test_catalog(reg, revision="a" * 40)
        with reg._connection() as db:
            key = db.execute(
                "SELECT membership_id FROM memberships WHERE service_id='kitchen' AND local_name='B'"
            ).fetchone()[0]
            info = team_binding.binding_info(reg, db, 1001, key)
        args = reg, 1001, key, info["revision"], 909, "new_user"
        team_binding.confirm_binding(*args, team_binding.preview_binding(*args)["token"])
        first = next(iter(self.slots))
        change = {"event_date": date.fromisoformat(first), "task": HEAD, "old_name": "A",
                  "substitute": {"name": "D", "telegram_id": 504}}
        self.assertEqual(reg.validate_replacement_batch("kitchen", [change])[first][DUTY], ["B"])
        self.assertEqual(reg.get_schedule_plan("kitchen", "2099-01")["approved_exceptions"],
                         plan["approved_exceptions"])

    def test_batch_and_poll_keep_untouched_qualification_exception(self):
        from bot import replacement
        from bot.replacement_options import build_options

        reg = self.registry
        plan = self.approve_editor_exceptions(first_team="B")
        first = next(iter(self.slots))
        poll = {"poll_id": "test", "service_id": "kitchen", "event_date": first,
                "task": HEAD, "old_name": "A", "old_telegram_id": 501}
        answer = {"telegram_id": 504, "can": True, "full_name": "D", "username": ""}
        with patch.object(reg, "list_poll_answers", return_value=[answer]):
            self.assertEqual(replacement.choose_volunteer(reg, poll), answer)
        option, = build_options(
            reg, "kitchen", date.fromisoformat(first), HEAD, "A", {"name": "D", "telegram_id": 504},
            schedule_plan.plan_events(plan, reg.readiness_people("kitchen")),
        )
        self.assertIsNone(option["error"])
        expected = {HEAD: ["D"], TEAM: ["B"], DUTY: ["B"]}
        self.assertEqual(reg.validate_replacement_batch("kitchen", option["changes"]), {first: expected})
        self.assertEqual(reg.set_replacement_batch("kitchen", option["changes"], actor_id=1001), [])
        self.assertEqual(reg.effective_assignments("kitchen", first, keyed=True), expected)
        self.assertEqual(reg.get_schedule_plan("kitchen", "2099-01")["approved_exceptions"],
                         plan["approved_exceptions"])

    def test_replacements_recheck_actual_accounts_and_new_dependency_violations(self):
        reg = self.registry
        self.approve_editor_exceptions(first_team="B")
        first, second, *_ = self.slots

        def check_blocked(day, task, old, name, account, reason):
            change = {"event_date": date.fromisoformat(day), "task": task, "old_name": old,
                      "substitute": {"name": name, "telegram_id": account}}
            with self.assertRaisesRegex(ValueError, reason):
                reg.set_replacement_batch("kitchen", [change], actor_id=1001)
            with self.assertRaisesRegex(ValueError, reason):
                reg.set_replacement("kitchen", day, task, old, name, account, "", "poll", None)
            self.assertEqual(reg.list_replacements("kitchen", day), [])

        check_blocked(first, TEAM, "B", "C", 503, "не входит в смену")
        check_blocked(first, DUTY, "B", "C", 503, "не входит в смену")
        self.assertIn("нет допуска", "\n".join(reg.replacement_assignment_errors(
            "kitchen", second, DUTY, "C", "B", telegram_id=502,
        )))
        reg.set_service_member_tasks(1001, "kitchen", "C", [TEAM])
        check_blocked(second, HEAD, "A", "D", 504, "нет допуска")
        reg.bind_service_member(1001, "kitchen", "B", 505, tasks=[TEAM])
        check_blocked(first, HEAD, "A", "D", 504, "нет допуска")

    def test_replacement_retains_the_original_account_when_a_qualified_namesake_joins(self):
        reg = self.registry
        self.approve_editor_exceptions(first_team="B")
        first = next(iter(self.slots))
        with reg._connection() as db:
            reg._write_contact(db, 1001, "kitchen", DUTY, "B", 505, "")
        after = reg.validate_replacement_batch("kitchen", [
            {"event_date": date.fromisoformat(first), "task": HEAD, "old_name": "A",
             "substitute": {"name": "D", "telegram_id": 504}},
        ])
        self.assertEqual(after[first][DUTY], ["B · 502"])
        self.assertTrue(reg.set_replacement("kitchen", first, HEAD, "A", "D", 504, "", "poll", None))
        self.assertEqual(reg.effective_assignments("kitchen", first, keyed=True), after[first])

    def test_telegram_reapproval_tracks_saved_account_when_plain_name_becomes_ambiguous(self):
        reg = self.registry
        original = self.approve_editor_exceptions(first_team="B")
        first, second, *_ = self.slots
        with reg._connection() as db:
            reg._write_contact(db, 1001, "kitchen", DUTY, "B", 505, "")
        slots = original["slots"]
        changed = {**slots, second: {**slots[second], HEAD: ["D"]}}
        draft = reg.set_schedule_slots(1001, "kitchen", "2099-01", changed, validate_new_people=True)
        self.assertEqual(reg.task_assignment_warnings("kitchen", changed, complete=True, month="2099-01"), [])
        with self.assertRaisesRegex(ValueError, "в воскресенье"):
            reg.set_schedule_day(1001, "kitchen", "2099-01", first, "B", -1, task=DUTY)
        with self.assertRaisesRegex(ValueError, "нет допуска"):
            reg.set_schedule_slots(1001, "kitchen", "2099-01", {**changed, second: slots[first]})
        approved = reg.approve_schedule_without_publication(
            1001, "kitchen", "2099-01", expected_version=reg.schedule_plan_version(draft),
        )
        self.assertEqual(approved["approved_slot_days"][first], original["approved_slot_days"][first])
        self.assertEqual(approved["approved_exceptions"], original["approved_exceptions"])
        self.assertEqual(approved["approved_one_off"], original["approved_one_off"])
        self.assertEqual(approved["approved"][first], slots[first])
        repeated = reg.approve_schedule_plan(1001, "kitchen", "2099-01", changed, chat_id=None, message_id=None,
                                             approved_slot_days=approved["approved_slot_days"])
        self.assertEqual(repeated["approved_exceptions"], original["approved_exceptions"])
        self.assertEqual(repeated["approved_one_off"], original["approved_one_off"])
        actual = reg.effective_assignments("kitchen", first, keyed=True)
        self.assertEqual(actual[TEAM], ["B · 502"])
        self.assertEqual(actual[DUTY], ["B · 502"])
        # A second roster change must not require rewriting the saved month.
        reg.set_responsible_contact(1001, "kitchen", DUTY, "Bob", 505)
        self.assertEqual(reg.task_assignment_warnings("kitchen", changed, month="2099-01"), [])
        self.assertEqual(reg.effective_assignments("kitchen", first, keyed=True)[DUTY], ["B"])

    def test_reapproval_does_not_give_a_rebound_qualified_account_the_previous_one_off(self):
        reg = self.registry
        original = self.approve_editor_exceptions(first_team="B")
        first, second, *_ = self.slots
        reg.bind_service_member(1001, "kitchen", "B", 505, tasks=[TEAM, DUTY])
        slots = original["slots"]
        changed = {**slots, second: {**slots[second], HEAD: ["D"]}}
        draft = reg.set_schedule_slots(1001, "kitchen", "2099-01", changed, validate_new_people=True)
        approved = reg.approve_schedule_without_publication(
            1001, "kitchen", "2099-01", expected_version=reg.schedule_plan_version(draft),
        )
        self.assertEqual(approved["approved_one_off"], original["approved_one_off"])
        self.assertEqual(reg.one_off_contacts("kitchen", date.fromisoformat(first))[DUTY, "B"], {})
        repeated = reg.approve_schedule_plan(1001, "kitchen", "2099-01", changed, chat_id=None, message_id=None)
        self.assertEqual(repeated["approved_one_off"], original["approved_one_off"])
        self.assertNotIn("B", reg.effective_assignments("kitchen", first, keyed=True)[DUTY])

    def approve_link_without_one_off(self):
        reg = self.registry
        self.approve_editor_exceptions()
        reg.bind_service_member(1001, "kitchen", "B", 502, tasks=[TEAM, DUTY])
        first = next(iter(self.slots))
        reg.set_schedule_day(1001, "kitchen", "2099-01", first, "B", 0)
        draft = reg.set_schedule_day(1001, "kitchen", "2099-01", first, "B", 0, task=DUTY)
        approved = reg.approve_schedule_without_publication(
            1001, "kitchen", "2099-01", expected_version=reg.schedule_plan_version(draft),
        )
        self.assertNotIn(502, [entry["telegram_id"] for entry in approved["approved_one_off"]])
        return approved

    def test_approved_link_exception_keeps_its_account_without_a_one_off_contact(self):
        reg = self.registry
        approved = self.approve_link_without_one_off()
        with reg._connection() as db:
            reg._write_contact(db, 1001, "kitchen", HEAD, "B", 505, "")
        self.assertEqual(reg.task_assignment_warnings("kitchen", approved["slots"], month="2099-01"), [])
        repeated = reg.approve_schedule_plan(1001, "kitchen", "2099-01", approved["slots"],
                                             chat_id=None, message_id=None)
        self.assertEqual(repeated["approved_exceptions"], approved["approved_exceptions"])

    def test_editor_rekeys_link_exception_and_day_overrides_when_namesake_joins_and_leaves(self):
        from bot.schedule_editor import execute

        reg = self.registry
        previous = self.approve_link_without_one_off()
        first = next(iter(self.slots))
        with reg._connection() as db:
            reg._write_contact(db, 1001, "kitchen", HEAD, "B", 505, "")
        for key in ("B · 502", "B"):
            if key == "B":
                reg.set_responsible_contact(1001, "kitchen", HEAD, "Bob", 505)
            load = execute(reg, 1001, "kitchen", "2099-01", {"action": "load"})
            self.assertEqual(load["approved"][first][DUTY], [key])
            draft = execute(reg, 1001, "kitchen", "2099-01", {"action": "create", "version": load["version"]})
            self.assertEqual(draft["errors"], [])
            self.assertEqual(draft["changes"], [])
            self.assertTrue(any("не входит в смену" in text for text in draft["warnings"]))
            stored = reg.get_schedule_plan("kitchen", "2099-01")
            self.assertEqual(stored["days"][first], {key: 0, task_day_key(key, DUTY): 0})
            for field in ("approved", "approved_days", "approved_slot_days", "approved_fixed_days"):
                self.assertEqual(stored[field], previous[field])
            execute(reg, 1001, "kitchen", "2099-01", {
                "action": "approve", "version": draft["version"], "acknowledged_warnings": draft["warnings"],
            })
            previous = reg.get_schedule_plan("kitchen", "2099-01")
            required, = [issue for issue in previous["approved_exceptions"] if issue["kind"] == "required"]
            self.assertEqual((required["person"], required["telegram_id"]), (key, 502))
            self.assertEqual(previous["approved_slot_days"][first][DUTY], {key: 0})
            self.assertNotIn(502, [item["telegram_id"] for item in previous["approved_one_off"]])

    def test_editor_does_not_transfer_link_exception_to_new_owner_of_name(self):
        from bot.schedule_editor import execute

        reg = self.registry
        original = self.approve_link_without_one_off()
        reg.bind_service_member(1001, "kitchen", "B", 505, tasks=[TEAM, DUTY])
        load = execute(reg, 1001, "kitchen", "2099-01", {"action": "load"})
        draft = execute(reg, 1001, "kitchen", "2099-01", {"action": "create", "version": load["version"]})
        self.assertNotEqual(draft["slots"][next(iter(self.slots))][DUTY], ["B"])
        self.assertTrue(any("«B» нет в составе" in text for text in draft["errors"]))
        with self.assertRaisesRegex(ValueError, "нет в составе"):
            execute(reg, 1001, "kitchen", "2099-01", {
                "action": "approve", "version": draft["version"], "acknowledged_warnings": draft["warnings"],
            })
        self.assertEqual(reg.get_schedule_plan("kitchen", "2099-01")["approved_exceptions"],
                         original["approved_exceptions"])

    def test_namesake_rename_keeps_team_and_duty_together_for_replacements_and_day_edits(self):
        reg = self.registry
        original = self.approve_editor_exceptions(namesake=True)
        first = next(iter(self.slots))
        reg.set_responsible_contact(1001, "kitchen", DUTY, "Bob", 505)
        change = {"event_date": date.fromisoformat(first), "task": HEAD, "old_name": "A",
                  "substitute": {"name": "D", "telegram_id": 504}}
        after = reg.validate_replacement_batch("kitchen", [change])
        self.assertEqual(after[first][HEAD], ["D"])
        self.assertEqual(reg.replacement_assignment_errors("kitchen", first, HEAD, "A", "D", telegram_id=504), [])
        for role in (TEAM, DUTY):
            with self.assertRaisesRegex(ValueError, "в воскресенье"):
                reg.set_schedule_day(1001, "kitchen", "2099-01", first, "B · 502", -1, task=role)
        draft = reg.set_schedule_day(1001, "kitchen", "2099-01", first, "E", -1, task="пироги")
        approved = reg.approve_schedule_without_publication(
            1001, "kitchen", "2099-01", expected_version=reg.schedule_plan_version(draft),
        )
        self.assertEqual(approved["approved"], original["approved"])
        self.assertEqual(approved["approved_slot_days"][first]["пироги"], {"E": -1})
        self.assertEqual(reg.effective_assignments("kitchen", "2099-01-03", keyed=True), {"пироги": ["E"]})
        before = reg.effective_assignments("kitchen", first, keyed=True)
        self.assertEqual(before[TEAM], ["B"])
        self.assertEqual(before[DUTY], ["B"])
        after = reg.validate_replacement_batch("kitchen", [change])
        self.assertEqual(after[first], {**before, HEAD: ["D"]})
        self.assertTrue(reg.set_replacement("kitchen", first, HEAD, "A", "D", 504, "", "poll", None))
        self.assertEqual(reg.effective_assignments("kitchen", first, keyed=True), after[first])
        old_name, = reg.effective_assignments("kitchen", first)[TEAM]
        with self.assertRaisesRegex(ValueError, "не входит в смену"):
            reg.validate_replacement_batch("kitchen", [
                {**change, "task": TEAM, "old_name": old_name, "substitute": {"name": "C", "telegram_id": 503}},
            ])
        self.assertIn("не входит в смену", "\n".join(reg.replacement_assignment_errors(
            "kitchen", first, TEAM, old_name, "C", telegram_id=503,
        )))
        # A coordinated replacement of both roles must also survive the locked save.
        pair = [{**change, "task": task, "old_name": "B", "old_telegram_id": 502,
                 "substitute": {"name": "C", "telegram_id": 503}} for task in (TEAM, DUTY)]
        self.assertEqual(reg.set_replacement_batch("kitchen", pair, actor_id=1001), [])
        self.assertEqual(reg.effective_assignments("kitchen", first, keyed=True),
                         {HEAD: ["D"], TEAM: ["C"], DUTY: ["C"]})

    def test_stale_key_never_resolves_to_a_different_account_with_the_old_name(self):
        reg = self.registry
        original = self.approve_editor_exceptions(namesake=True)
        first, second, *_ = self.slots
        reg.set_responsible_contact(1001, "kitchen", DUTY, "Bob", 505)
        # A constructed key was never approved for this slot, even if its ID is genuine.
        slots = original["slots"]
        with self.assertRaisesRegex(ValueError, "нет допуска"):
            reg.set_schedule_slots(1001, "kitchen", "2099-01", {
                **slots, second: {**slots[second], DUTY: ["C · 503"]},
            })
        reg.bind_service_member(1001, "kitchen", "B", 507, tasks=[TEAM])
        self.assertNotIn("B", reg.effective_assignments("kitchen", first, keyed=True)[TEAM])
        self.assertIn("нет допуска", "\n".join(reg.replacement_assignment_errors(
            "kitchen", first, HEAD, "A", "D", telegram_id=504,
        )))
        with self.assertRaisesRegex(ValueError, "нет допуска"):
            reg.validate_replacement_batch("kitchen", [
                {"event_date": date.fromisoformat(first), "task": HEAD, "old_name": "A",
                 "substitute": {"name": "D", "telegram_id": 504}},
            ])

    def test_replacement_does_not_restore_a_previously_resolved_team_violation(self):
        reg = self.registry
        self.approve_editor_exceptions()
        first = next(iter(self.slots))
        self.assertTrue(reg.set_replacement("kitchen", first, TEAM, "A", "B", 502, "", "poll", None))
        self.assertIn("не входит в смену", "\n".join(reg.replacement_assignment_errors(
            "kitchen", first, TEAM, "B", "C", telegram_id=503,
        )))
        with self.assertRaisesRegex(ValueError, "не входит в смену"):
            reg.validate_replacement_batch("kitchen", [
                {"event_date": date.fromisoformat(first), "task": TEAM, "old_name": "B",
                 "substitute": {"name": "C", "telegram_id": 503}},
            ])

    def test_confirmed_exceptions_survive_telegram_edit_approval_and_publication(self):
        from tests.test_schedule_plan import fake_bot

        original = self.approve_editor_exceptions()
        self.assertEqual({issue["kind"] for issue in original["approved_exceptions"]},
                         {"qualification", "required", "overlap"})
        self.assertEqual(original["approval_warnings"], [])
        reg = ServiceRegistry(self.path)
        reg.initialize(1001, -10001)
        first, second, third, *_ = self.slots
        slots = original["slots"]
        changed = {**slots, second: {**slots[second], HEAD: ["D"]}}
        reg.set_schedule_slots(1001, "kitchen", "2099-01", changed, validate_new_people=True)
        draft = reg.set_schedule_day(1001, "kitchen", "2099-01", second, "D", None)
        self.assertEqual(reg.task_assignment_warnings("kitchen", changed, complete=True, month="2099-01"), [])
        saved = reg.approve_schedule_without_publication(
            1001, "kitchen", "2099-01", expected_version=reg.schedule_plan_version(draft),
        )
        self.assertEqual(saved["approved"], changed)
        self.assertEqual(saved["approved_one_off"], original["approved_one_off"])
        self.assertEqual(saved["approved_exceptions"], original["approved_exceptions"])
        bot = fake_bot()
        service = reg.get_service("kitchen")
        with patch.object(reg, "validate_task_assignments", side_effect=AssertionError):
            asyncio.run(schedule_plan.publish(
                bot, reg, service, saved, 1001, logging.getLogger("test"), 4096, approved_only=True,
            ))
        bot.send_message.assert_awaited_once()
        for text in ("нет допуска", "разными людьми", "не входит в смену"):
            self.assertNotIn(text, bot.send_message.await_args.args[1])
        changed[third] = {**slots[third], HEAD: ["D"]}
        draft = reg.set_schedule_slots(1001, "kitchen", "2099-01", changed)
        published = asyncio.run(schedule_plan.publish(
            bot, reg, service, draft, 1001, logging.getLogger("test"), 4096,
        ))
        self.assertEqual(published["approved"], changed)
        self.assertEqual(published["approved_exceptions"], original["approved_exceptions"])
        self.assertEqual(published["approved_one_off"], original["approved_one_off"])
        self.assertEqual(published["approval_warnings"], [])
        changed[first] = slots[second]
        draft = reg.set_schedule_slots(1001, "kitchen", "2099-01", changed)
        fixed = reg.approve_schedule_without_publication(
            1001, "kitchen", "2099-01", expected_version=reg.schedule_plan_version(draft),
        )
        self.assertEqual(fixed["approved_exceptions"], [])
        self.assertEqual(fixed["approved_one_off"], [])
        with self.assertRaisesRegex(ValueError, "нет допуска"):
            reg.set_schedule_slots(1001, "kitchen", "2099-01", slots)

    def test_confirmed_exceptions_do_not_transfer_to_new_people_dates_or_accounts(self):
        reg = self.registry
        original = self.approve_editor_exceptions()
        first, second, *_ = self.slots
        slots = original["slots"]
        for day, role, reason in (
            (second, slots[first], "нет допуска"),
            (first, {**slots[first], DUTY: ["D"]}, "нет допуска"),
            (first, {**slots[first], DUTY: ["C"]}, "не входит в смену"),
            (first, {**slots[first], HEAD: ["D"], TEAM: ["D"]}, "разными людьми"),
            (first, {**slots[first], DUTY: ["B", "C"]}, "ровно один"),
        ):
            changed = {**slots, day: role}
            with self.subTest(day=day, role=role):
                with self.assertRaisesRegex(ValueError, reason):
                    reg.set_schedule_slots(1001, "kitchen", "2099-01", changed)
                with self.assertRaisesRegex(ValueError, reason):
                    reg.approve_schedule_plan(1001, "kitchen", "2099-01", changed, chat_id=None, message_id=None)
        with self.assertRaisesRegex(ValueError, "в воскресенье"):
            reg.set_schedule_day(1001, "kitchen", "2099-01", first, "B", 1)
        self.assertEqual(reg.get_schedule_plan("kitchen", "2099-01"), original)
        reg.bind_service_member(1001, "kitchen", "B", 505, tasks=[TEAM])
        with self.assertRaisesRegex(ValueError, "нет допуска"):
            reg.set_schedule_slots(1001, "kitchen", "2099-01", slots)

    def test_new_excel_import_neither_inherits_nor_preserves_editor_exceptions(self):
        reg = self.registry
        original = self.approve_editor_exceptions()
        first, second, *_ = self.slots
        slots = original["slots"]
        params = dict(dates=list(slots), days={}, tasks=original["tasks"])
        with self.assertRaisesRegex(ValueError, "нет допуска"):
            reg.import_excel_plan(1001, "kitchen", "2099-01", slots=slots, **params)
        self.assertEqual(reg.get_schedule_plan("kitchen", "2099-01"), original)
        loaded = reg.import_excel_plan(
            1001, "kitchen", "2099-01", slots={**slots, first: slots[second]}, **params,
        )
        self.assertEqual(loaded["approved_exceptions"], [])
        with self.assertRaisesRegex(ValueError, "нет допуска"):
            reg.set_schedule_slots(1001, "kitchen", "2099-01", slots)

    def test_cancel_clears_editor_exceptions(self):
        original = self.approve_editor_exceptions()
        self.registry.cancel_schedule_approval("kitchen", "2099-01")
        self.assertEqual(self.registry.get_schedule_plan("kitchen", "2099-01")["approved_exceptions"], [])
        with self.assertRaisesRegex(ValueError, "нет допуска"):
            self.registry.set_schedule_slots(1001, "kitchen", "2099-01", original["slots"])

    def test_only_editor_can_acknowledge_dependency_exceptions(self):
        self.set_mode("required")
        day = next(iter(self.slots))
        slots = {day: {HEAD: ["A"], TEAM: ["A"], DUTY: ["B"]}}
        warnings = self.registry.task_assignment_warnings("kitchen", slots, editor_override=True)
        self.assertEqual(len(warnings), 3)
        for reason in ("не входит в смену", "нет допуска", "разными людьми"):
            self.assertIn(reason, "\n".join(warnings))
        for acknowledgement in (None, warnings[:1]):
            with self.assertRaises(AssignmentWarnings):
                self.registry.validate_task_assignments(
                    "kitchen", slots, editor_override=True, acknowledged_warnings=acknowledgement,
                )
        self.registry.validate_task_assignments(
            "kitchen", slots, editor_override=True, acknowledged_warnings=warnings,
        )
        ordinary = self.registry.save_schedule_draft(
            "kitchen", "2099-01", run_id=None, dates=[day], tasks=self.registry.plan_tasks("kitchen"),
            slots=slots, last_served={},
        )
        with self.assertRaisesRegex(ValueError, "не входит в смену"):
            self.registry.approve_schedule_without_publication(
                1001, "kitchen", "2099-01", expected_version=self.registry.schedule_plan_version(ordinary),
                acknowledged_warnings=warnings, editor_warnings=warnings, expected_editor_version="forged",
            )
        self.assertIsNone(self.registry.get_schedule_plan("kitchen", "2099-01")["approved"])

    def test_editor_cannot_override_invalid_assignment_structure(self):
        self.set_mode("required")
        day = next(iter(self.slots))
        roles = self.slots[day]
        tasks = [task for task in self.registry.plan_tasks("kitchen") if task["name"] != HEAD]
        for slots, kwargs, reason in (
            ({day: {**roles, TEAM: ["B", "B"]}}, {}, "дважды"),
            ({day: {**roles, DUTY: ["C", "A"]}}, {}, "ровно один"),
            ({day: roles}, {"tasks": tasks}, "отсутствует основная задача"),
            ({"2099-01-01": roles}, {}, "в воскресенье"),
            ({day: roles}, {"days": {day: {"A": 1}}}, "в воскресенье"),
            ({day: roles}, {"approved_slot_days": {day: {TEAM: {"B": -2}}}}, "в воскресенье"),
        ):
            with self.subTest(slots=slots, kwargs=kwargs), self.assertRaisesRegex(ValueError, reason):
                self.registry.task_assignment_warnings("kitchen", slots, editor_override=True, **kwargs)

    def test_mode_change_requires_approval_without_claiming_days_changed(self):
        self.set_mode("preferred")
        self.registry.import_excel_plan(
            1001, "kitchen", "2099-01", dates=list(self.slots), slots=self.slots,
            days={}, tasks=self.registry.plan_tasks("kitchen"),
        )
        self.set_mode("required")
        plan = self.registry.get_schedule_plan("kitchen", "2099-01")
        self.assertTrue(plan["dirty"])
        self.assertFalse(plan["republish"])
        self.assertEqual(schedule_plan.change_lines(plan, [], plan["approved"], {}), [])

    def test_anchor_minimum_change_requires_approval_without_changing_days(self):
        self.registry.set_service_task_people_needed(1001, "kitchen", TEAM, 1, 2)
        self.set_mode("preferred")
        original = self.registry.import_excel_plan(
            1001, "kitchen", "2099-01", dates=list(self.slots), slots=self.slots,
            days={}, tasks=self.registry.plan_tasks("kitchen"),
        )
        self.registry.set_service_task_people_needed(1001, "kitchen", TEAM, 2, 2)
        plan = self.registry.get_schedule_plan("kitchen", "2099-01")
        self.assertTrue(plan["dirty"])
        self.assertFalse(plan["republish"])
        self.assertEqual(plan["tasks"], [
            {**task, "needed": 2} if task["name"] == TEAM else task
            for task in original["tasks"]
        ])
        for field in ("approved_tasks", "approved", "approved_days", "approved_at", "slots", "days"):
            self.assertEqual(plan[field], original[field], field)
        self.assertEqual(schedule_plan.change_lines(plan, [], plan["approved"], {}), [])
        summary = readiness.summarize(self.registry, self.run_data, assume_free=True)
        text = schedule_plan.plan_text("КУХНЯ", plan, summary, timezone.utc)
        self.assertIn("Есть правки после утверждения", text)
        self.registry.set_service_task_people_needed(1001, "kitchen", TEAM, 1, 2)
        self.assertFalse(self.registry.get_schedule_plan("kitchen", "2099-01")["dirty"])

    def test_staffing_updates_only_matching_current_and_future_working_tasks(self):
        def draft(day, task):
            return self.registry.save_schedule_draft(
                "kitchen", day[:7], run_id=None, dates=[day],
                tasks=[{"name": task, "needed": 1, "max": 1, "day": -2}],
                slots={day: {task: ["B"]}}, days={day: {"B": 1}}, last_served={},
            )

        past = draft("2098-12-07", TEAM)
        current = draft("2099-01-04", TEAM)
        future = draft("2099-02-01", TEAM)
        other = draft("2099-03-01", HEAD)
        with patch("bot.service_registry._current_month", return_value="2099-01"):
            self.registry.set_service_task_people_needed(1001, "kitchen", TEAM, 1, 3)
        for before in (past, other):
            self.assertEqual(self.registry.get_schedule_plan("kitchen", before["month"]), before)
        for before in (current, future):
            actual = self.registry.get_schedule_plan("kitchen", before["month"])
            self.assertEqual(actual["tasks"], [{**before["tasks"][0], "max": 3}])
            self.assertEqual(actual["days"], before["days"])
            self.assertEqual(actual["slots"], before["slots"])
            self.assertFalse(actual["republish"])

    def test_reordering_alternative_tasks_does_not_require_approval(self):
        self.set_mode("preferred")
        self.registry.import_excel_plan(
            1001, "kitchen", "2099-01", dates=list(self.slots), slots=self.slots,
            days={}, tasks=self.registry.plan_tasks("kitchen"),
        )
        self.registry.set_task_dependency(
            1001, "kitchen", DUTY, [TEAM, HEAD], mode="preferred",
        )
        plan = self.registry.get_schedule_plan("kitchen", "2099-01")
        self.assertEqual(dependent_tasks(plan["tasks"]), {DUTY: (TEAM, HEAD)})
        self.assertEqual(dependent_tasks(plan["approved_tasks"]), {DUTY: (HEAD, TEAM)})
        self.assertFalse(plan["dirty"])
        self.registry.set_task_dependency(1001, "kitchen", DUTY, [TEAM], mode="preferred")
        self.assertTrue(self.registry.get_schedule_plan("kitchen", "2099-01")["dirty"])

    def test_publish_with_max_approves_mode_and_staffing_changes_with_same_assignments(self):
        from tests.test_max_api import mock_max
        from tests.test_schedule_plan import fake_bot

        async def run():
            logger = logging.getLogger("test")
            bot = fake_bot()
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.set_group_chat(1001, "kitchen", -1005555, enabled=True)
            code = self.registry.issue_max_link_code(1001, "kitchen")
            self.registry.redeem_max_link_code(code, -9001, "Команда")
            await client.deliver(self.registry, logger)
            service = self.registry.get_service("kitchen")
            self.registry.bind_service_member(1001, "kitchen", "A", 501, tasks=[HEAD, DUTY])
            self.set_mode("preferred")
            draft = self.registry.save_schedule_draft(
                "kitchen", "2099-01", run_id=None, dates=list(self.slots),
                tasks=self.registry.plan_tasks("kitchen"),
                slots={day: {**tasks, DUTY: ["A"]} for day, tasks in self.slots.items()},
                last_served={},
            )
            first = await schedule_plan.publish(
                bot, self.registry, service, draft, 1001, logger, 4096,
            )
            self.assertTrue(first["max_sent"])
            session.request.reset_mock()
            self.set_mode("required")
            changed = self.registry.get_schedule_plan("kitchen", "2099-01")
            self.assertTrue(changed["dirty"])
            result = await schedule_plan.publish(
                bot, self.registry, service, changed, 1001, logger, 4096,
            )
            saved = self.registry.get_schedule_plan("kitchen", "2099-01")
            self.assertEqual(dependency_modes(saved["approved_tasks"]), {DUTY: "required"})
            self.assertFalse(saved["dirty"])
            self.assertTrue(result["max_unchanged"])
            session.request.assert_not_called()

            self.registry.set_service_task_people_needed(1001, "kitchen", TEAM, 1, 2)
            changed = self.registry.get_schedule_plan("kitchen", "2099-01")
            self.assertTrue(changed["dirty"])
            self.assertFalse(changed["republish"])
            saved = await schedule_plan.publish(
                bot, self.registry, service, changed, 1001, logger, 4096,
            )
            self.assertFalse(saved["dirty"])
            team = next(task for task in saved["approved_tasks"] if task["name"] == TEAM)
            self.assertEqual((team["needed"], team["max"]), (1, 2))

        asyncio.run(run())

    def test_legacy_rule_migrates_without_changing_warning_behavior(self):
        self.set_mode(None)
        with self.registry._connection() as db:
            db.execute("ALTER TABLE service_task_dependencies DROP COLUMN dependency_mode")
        for _ in range(2):
            self.registry.initialize(1001, -10001)
            self.assertEqual(dependency_modes(self.registry.plan_tasks("kitchen")), {})
            warnings = self.registry.task_assignment_warnings("kitchen", self.slots)
            self.assertEqual(len(warnings), len(self.slots))
            self.assertIn("не входит в смену", warnings[0])

    def test_mode_change_during_calculation_rejects_stale_draft_without_together_pairs(self):
        self.set_mode("preferred")
        self.registry.import_excel_plan(
            1001, "kitchen", "2099-01", dates=list(self.slots), slots=self.slots,
            days={}, tasks=self.registry.plan_tasks("kitchen"),
        )
        self.assertIsNone(self.registry.together_revision("kitchen", "2099-01"))

        def summarize_after_change(*args, **kwargs):
            self.set_mode("required")
            return readiness.summarize(*args, **kwargs)

        with patch("bot.schedule_plan.summarize", side_effect=summarize_after_change):
            with self.assertRaisesRegex(StaleDraftRefresh, "Связь задач"):
                asyncio.run(schedule_plan.build_draft(
                    self.registry, self.run_data, None, logging.getLogger("test"),
                ))
        plan = self.registry.get_schedule_plan("kitchen", "2099-01")
        self.assertEqual(dependency_modes(plan["tasks"]), {DUTY: "required"})
        self.assertEqual(dependency_modes(plan["approved_tasks"]), {DUTY: "preferred"})
        self.assertEqual(plan["slots"], self.slots)

    def test_change_direction_checks_prior_rule_and_rolls_back_on_error(self):
        self.set_mode("preferred", expected_dependency=())
        original = (DUTY, (HEAD, TEAM), "preferred")
        for expected in ((), (DUTY, (HEAD,), "preferred"), (DUTY, (HEAD, TEAM), "required")):
            with self.assertRaisesRegex(ValueError, "изменилась"):
                self.set_mode("required", expected_dependency=expected)
        with self.assertRaises(ValueError):
            self.set_mode("invalid")
        with self.assertRaisesRegex(ValueError, "изменилась"):
            self.registry.set_task_dependency(
                1001, "kitchen", HEAD, [DUTY], replace_duty=TEAM, mode="required",
            )
        reverse = dict(mode="required", replace_duty=DUTY, expected_dependency=original)
        with self.registry._connection() as db:
            db.execute(
                "CREATE TRIGGER reject_reverse BEFORE INSERT ON service_task_dependencies "
                "BEGIN SELECT RAISE(ABORT, 'test'); END"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.registry.set_task_dependency(1001, "kitchen", HEAD, [DUTY], **reverse)
        with self.registry._connection() as db:
            db.execute("DROP TRIGGER reject_reverse")
        self.registry.set_task_dependency(1001, "kitchen", HEAD, [DUTY], **reverse)
        tasks = self.registry.plan_tasks("kitchen")
        self.assertEqual(dependent_tasks(tasks), {HEAD: (DUTY,)})
        self.assertEqual(dependency_modes(tasks), {HEAD: "required"})
        self.registry.set_task_dependency(1001, "kitchen", HEAD, [])
        self.assertEqual(dependent_tasks(self.registry.plan_tasks("kitchen")), {})

    def test_readiness_editor_and_excel_use_current_mode_and_keep_approved_snapshot(self):
        self.set_mode("preferred")
        catalog = schedule_plan.plan_tasks(self.registry, "kitchen")
        self.assertEqual(dependency_modes(catalog), {DUTY: "preferred"})
        summary = readiness.summarize(self.registry, self.run_data, assume_free=True)
        self.assertFalse(summary.plan.gaps())
        self.assertEqual(self.registry.task_assignment_warnings("kitchen", self.slots), [])
        day = next(iter(self.slots))
        plan = {"slots": {day: {**self.slots[day], DUTY: []}}, "tasks": catalog}
        self.assertIn("C", sum(schedule_plan.candidates(plan, summary, day, DUTY), []))
        excel = dict(
            dates=list(self.slots), slots=self.slots, days={},
            tasks=[{**task, "dependency_mode": "required"} for task in catalog],
        )
        approved = self.registry.import_excel_plan(1001, "kitchen", "2099-01", **excel)
        self.assertEqual(dependency_modes(approved["approved_tasks"]), {DUTY: "preferred"})
        self.set_mode("required")
        changed = self.registry.get_schedule_plan("kitchen", "2099-01")
        self.assertEqual(dependency_modes(changed["tasks"]), {DUTY: "required"})
        self.assertEqual(changed["approved_tasks"], approved["approved_tasks"])
        self.assertEqual(changed["approved"], self.slots)
        plan["tasks"] = changed["tasks"]
        self.assertNotIn("C", sum(schedule_plan.candidates(plan, summary, day, DUTY), []))
        with self.assertRaisesRegex(ValueError, "не входит в смену"):
            self.registry.set_schedule_slots(1001, "kitchen", "2099-01", self.slots)
        with self.assertRaisesRegex(ValueError, "не входит в смену"):
            self.registry.import_excel_plan(
                1001, "kitchen", "2099-01", **{**excel, "tasks": catalog},
            )
        with self.assertRaisesRegex(ValueError, "не входит в смену"):
            self.registry.approve_schedule_plan(
                1001, "kitchen", "2099-01", self.slots, chat_id=None, message_id=None,
                acknowledged_warnings=[
                    f"{d} · {DUTY}: ответственный не входит в смену." for d in self.slots
                ],
            )

    def test_stricter_rule_allows_fixing_existing_draft_one_sunday_at_a_time(self):
        self.registry.bind_service_member(1001, "kitchen", "A", 501, tasks=[HEAD, DUTY])
        self.set_mode("preferred")
        self.registry.import_excel_plan(
            1001, "kitchen", "2099-01", dates=list(self.slots), slots=self.slots,
            days={}, tasks=self.registry.plan_tasks("kitchen"),
        )
        self.set_mode("required")
        first, second, third, *rest = self.slots

        def fixed(slots, day, name="A"):
            return {**slots, day: {**slots[day], DUTY: [name]}}

        def edit(slots):
            return self.registry.set_schedule_slots(1001, "kitchen", "2099-01", slots)

        partial = fixed(self.slots, first)
        plan = edit(partial)
        self.assertEqual(plan["slots"], partial)
        self.assertEqual(plan["approved"], self.slots)
        self.assertEqual(dependency_modes(plan["tasks"]), {DUTY: "required"})
        with self.assertRaisesRegex(ValueError, "не входит в смену"):
            self.registry.approve_schedule_plan(
                1001, "kitchen", "2099-01", partial, chat_id=None, message_id=None,
            )
        with self.assertRaisesRegex(ValueError, "допуска"):
            edit(fixed(partial, second, "B"))
        with self.assertRaisesRegex(ValueError, "не входит в смену"):
            edit(fixed(fixed(fixed(partial, second), third), first, "C"))
        with self.assertRaisesRegex(ValueError, "не входит в смену"):
            edit({**fixed(partial, second), third: {**partial[third], TEAM: []}})
        for day in [second, third, *rest]:
            partial = fixed(partial, day)
            self.assertEqual(edit(partial)["slots"], partial)
        approved = self.registry.approve_schedule_plan(
            1001, "kitchen", "2099-01", partial, chat_id=None, message_id=None,
        )
        self.assertEqual(approved["approved"], partial)

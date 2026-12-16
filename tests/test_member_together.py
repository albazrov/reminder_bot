import tempfile
from datetime import date
import unittest
from pathlib import Path

from bot.service_registry import ServiceRegistry


class MemberTogetherRegistryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.registry = ServiceRegistry(Path(folder.name) / "private" / "registry.sqlite3")
        self.registry.initialize(1001, -10001)
        for service in ("sound", "kitchen"):
            self.registry.set_service_enabled(1001, service, True)
        for service, name, user in (("sound", "A", 111), ("sound", "B", 222),
                                    ("kitchen", "C", 333), ("kitchen", "D", 444)):
            task = self.registry.list_service_tasks(service)[0]["name"]
            self.registry.bind_service_member(1001, service, name, user, tasks=[task])

    def test_pair_is_symmetric_survives_initialize_and_can_be_removed(self):
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        r.initialize(1001, -10001)
        self.assertEqual(r.member_together("sound", "A"), {"service_id": "kitchen", "name": "C"})
        self.assertEqual(r.member_together("kitchen", "C"), {"service_id": "sound", "name": "A"})
        r.set_member_together(1001, "kitchen", "C")
        self.assertIsNone(r.member_together("sound", "A"))
        self.assertEqual(r.list_member_together("kitchen"), [])

    def test_one_pair_per_member_and_failed_change_preserves_previous(self):
        r = self.registry
        r.set_member_together(1001, "sound", "A", "sound", "B")
        r.set_member_together(1001, "kitchen", "C", "kitchen", "D")
        with self.assertRaises(ValueError):
            r.set_member_together(1001, "sound", "A", "kitchen", "C")
        self.assertEqual(r.member_together("sound", "A")["name"], "B")
        self.assertEqual(r.member_together("sound", "B")["name"], "A")

    def test_change_releases_previous_partner(self):
        r = self.registry
        r.set_member_together(1001, "sound", "A", "sound", "B")
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        self.assertIsNone(r.member_together("sound", "B"))
        self.assertEqual(len(r.list_member_together("sound")), 1)

    def test_removing_member_cleans_both_ends_without_removing_partner(self):
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        r.remove_service_member(1001, "sound", "A")
        self.assertIsNone(r.member_together("kitchen", "C"))
        self.assertTrue(any(p["name"] == "C" for p in r.list_service_members("kitchen")))

    def test_self_unknown_and_same_telegram_identity_are_rejected(self):
        r = self.registry
        for service, name in (("sound", "A"), ("sound", "missing")):
            with self.assertRaises(ValueError):
                r.set_member_together(1001, "sound", "A", service, name)
        task = r.list_service_tasks("kitchen")[0]["name"]
        r.bind_service_member(1001, "kitchen", "Alias", 111, tasks=[task])
        with self.assertRaises(ValueError):
            r.set_member_together(1001, "sound", "A", "kitchen", "Alias")

    def test_stale_confirmation_does_not_replace_changed_pair(self):
        r = self.registry
        r.set_member_together(1001, "sound", "A", "sound", "B")
        with self.assertRaises(ValueError):
            r.set_member_together(1001, "sound", "A", "kitchen", "C", expected_peer=None)
        self.assertEqual(r.member_together("sound", "A")["name"], "B")

    def make_runs(self, *, reverse=False):
        days = ["2027-01-03", "2027-01-10"]
        return {service: self.registry.create_readiness_run(
            service, "2027-01", status="open", dates=days,
            reverse_poll=reverse, poll_id=f"poll-{service}",
            deadline="2026-12-30T18:00:00+00:00",
        ) for service in ("sound", "kitchen")}

    def test_real_registry_silent_follows_and_rebuild_order_is_consistent(self):
        from bot import readiness
        from bot.member_together import assigned_days
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        runs = self.make_runs()
        r.record_readiness_answer("poll-sound", 111, "", "", ["2027-01-10"])
        sound = readiness.summarize(r, runs["sound"])
        kitchen = readiness.summarize(r, runs["kitchen"])
        a = next(p["key"] for p in sound.people if p["name"] == "A")
        c = next(p["key"] for p in kitchen.people if p["name"] == "C")
        self.assertEqual(sound.together_notes, [])
        self.assertEqual(kitchen.together_notes, [])
        self.assertEqual(assigned_days(sound.plan, a), assigned_days(kitchen.plan, c))
        self.assertEqual(assigned_days(kitchen.plan, c), frozenset({date(2027, 1, 10)}))
        self.assertNotIn(c, kitchen.answered)
        self.assertEqual(r.list_readiness_answers(runs["kitchen"]["id"]), [])

    def test_real_registry_disjoint_answers_warn_without_mutating_votes(self):
        from bot import readiness
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        runs = self.make_runs()
        r.record_readiness_answer("poll-sound", 111, "", "", ["2027-01-03"])
        r.record_readiness_answer("poll-kitchen", 333, "", "", ["2027-01-10"])
        before = {s: r.list_readiness_answers(run["id"]) for s, run in runs.items()}
        summary = readiness.summarize(r, runs["sound"])
        self.assertEqual(len(summary.together_notes), 1)
        self.assertIn("не подтверждено", summary.together_notes[0])
        self.assertNotIn("подтвердите", summary.together_notes[0].lower())
        self.assertEqual(before, {s: r.list_readiness_answers(run["id"]) for s, run in runs.items()})

    def test_reverse_poll_silent_follows_but_explicit_refusal_is_not_silence(self):
        from bot import readiness
        from bot.member_together import assigned_days
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        runs = self.make_runs(reverse=True)
        r.record_readiness_answer("poll-sound", 111, "", "", ["2027-01-03"])
        summary = readiness.summarize(r, runs["kitchen"])
        c = next(p["key"] for p in summary.people if p["name"] == "C")
        self.assertEqual(summary.together_notes, [])
        self.assertEqual(assigned_days(summary.plan, c), frozenset({date(2027, 1, 10)}))
        r.record_readiness_answer("poll-kitchen", 333, "", "", [readiness.UNAVAILABLE_ALL])
        summary = readiness.summarize(r, runs["kitchen"])
        self.assertTrue(summary.together_notes)
        self.assertEqual(assigned_days(summary.plan, c), frozenset())

    def test_manual_change_shows_informational_note_and_does_not_change_other_plan(self):
        from bot import readiness, schedule_plan
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        runs = self.make_runs()
        for service, user in (("sound", 111), ("kitchen", 333)):
            r.record_readiness_answer(f"poll-{service}", user, "", "", ["2027-01-10"])
        people = {service: r.readiness_people(service) for service in runs}
        keys = {p["name"]: p["key"] for group in people.values() for p in group}
        task = {service: r.plan_tasks(service)[0] for service in runs}
        plans = {}
        for service, name in (("sound", "A"), ("kitchen", "C")):
            plans[service] = r.save_schedule_draft(
                service, "2027-01", run_id=runs[service]["id"], dates=runs[service]["dates"],
                tasks=[task[service]], slots={
                    "2027-01-03": {task[service]["name"]: []},
                    "2027-01-10": {task[service]["name"]: [keys[name]]},
                }, last_served={},
            )
        original = r.get_schedule_plan("kitchen", "2027-01")
        changed = {**plans["sound"], "slots": {
            "2027-01-03": {task["sound"]["name"]: [keys["A"]]},
            "2027-01-10": {task["sound"]["name"]: []},
        }}
        summary = schedule_plan.plan_summary(r, changed, runs["sound"])
        self.assertTrue(summary.together_notes)
        self.assertIn("не подтверждено", summary.together_notes[0])
        self.assertEqual(r.get_schedule_plan("kitchen", "2027-01"), original)

    def test_flexible_window_day_is_saved_in_draft(self):
        import asyncio
        import logging
        from bot import schedule_plan
        r = self.registry
        r.set_service_enabled(1001, "office_cleaning", True)
        task = r.list_service_tasks("office_cleaning")[0]["name"]
        r.set_service_task_window(1001, "office_cleaning", task, -1, 1)
        for name, user in (("Office A", 555), ("Office spare", 666)):
            r.bind_service_member(1001, "office_cleaning", name, user, tasks=[task])
        r.set_member_together(1001, "office_cleaning", "Office A", "kitchen", "C")
        self.make_runs()
        r.record_readiness_answer("poll-kitchen", 333, "", "", ["2027-01-03"])
        plan = asyncio.run(schedule_plan.build_draft(
            r, schedule_plan.free_run("office_cleaning", 2027, 1), None,
            logging.getLogger("test-together"),
        ))
        people = r.readiness_people("office_cleaning")
        key = next(p["key"] for p in people if p["name"] == "Office A")
        self.assertTrue(plan["days"])
        self.assertEqual(schedule_plan.served_days(plan, people)[key], {date(2027, 1, 3)})
        self.assertEqual(r.get_schedule_plan("office_cleaning", "2027-01")["days"], plan["days"])

    def test_duplicate_vote_does_not_change_last_answer_priority(self):
        from unittest.mock import patch
        r = self.registry
        run = self.make_runs()["sound"]
        with patch("bot.service_registry._utc_now", return_value="2026-12-01T10:00:00+00:00"):
            r.record_readiness_answer("poll-sound", 111, "", "", ["2027-01-03"])
        with patch("bot.service_registry._utc_now", return_value="2026-12-01T11:00:00+00:00"):
            r.record_readiness_answer("poll-sound", 111, "", "", ["2027-01-03"])
        self.assertEqual(r.list_readiness_answers(run["id"])[0]["answered_at"], "2026-12-01T10:00:00+00:00")
        with patch("bot.service_registry._utc_now", return_value="2026-12-01T12:00:00+00:00"):
            r.record_readiness_answer("poll-sound", 111, "", "", ["2027-01-10"])
        self.assertEqual(r.list_readiness_answers(run["id"])[0]["answered_at"], "2026-12-01T12:00:00+00:00")

    def test_primary_vote_changed_during_calculation_is_rejected(self):
        import asyncio
        import logging
        from unittest.mock import patch
        from bot import readiness, schedule_plan
        from bot.service_registry import StaleDraftRefresh
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        runs = self.make_runs()
        r.record_readiness_answer("poll-sound", 111, "", "", ["2027-01-03"])
        original = readiness.build_plan
        changed = False
        def during(data):
            nonlocal changed
            if not changed:
                changed = True
                r.record_readiness_answer("poll-sound", 111, "", "", ["2027-01-10"])
            return original(data)
        with patch("bot.readiness.build_plan", side_effect=during):
            with self.assertRaises(StaleDraftRefresh):
                asyncio.run(schedule_plan.build_draft(r, runs["sound"], None, logging.getLogger("test-together")))
        self.assertIsNone(r.get_schedule_plan("sound", "2027-01"))

    def test_changed_partner_vote_rejects_stale_draft_save(self):
        from bot.service_registry import StaleDraftRefresh
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        self.make_runs()
        revision = r.together_revision("sound", "2027-01")
        r.record_readiness_answer("poll-kitchen", 333, "", "", ["2027-01-10"])
        with self.assertRaises(StaleDraftRefresh):
            r.save_schedule_draft("sound", "2027-01", run_id=None, dates=[], tasks=[],
                                  slots={}, last_served={}, expected_together=revision)
        self.assertIsNone(r.get_schedule_plan("sound", "2027-01"))

    def test_permissions_required_on_both_services(self):
        r = self.registry
        r.add_service_admin(1001, "sound", 2002)
        with self.assertRaises(PermissionError):
            r.set_member_together(2002, "sound", "A", "kitchen", "C")
        r.set_member_together(2002, "sound", "A", "sound", "B")
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        with self.assertRaises(PermissionError):
            r.set_member_together(2002, "sound", "A")


class TogetherPlannerTest(unittest.TestCase):
    def data(self, free, needed=None, tasks=None, offsets=None):
        from datetime import date
        from bot.schedule_planner import PlanInput
        days = tuple(date(2027, 1, n) for n in (3, 10))
        return PlanInput(
            dates=days, needed=needed or {"Task": 1},
            tasks={p: frozenset((tasks or {}).get(p, ["Task"])) for p in free},
            free={p: frozenset(days[i] for i in indices) for p, indices in free.items()},
            slot_dates=offsets or {},
        )

    def solve(self, inputs, pair, times=None, frozen=None):
        from bot.schedule_planner import build_plan
        from bot.member_together import coordinate
        plans = {s: build_plan(data) for s, data in inputs.items()}
        return coordinate(plans, inputs, [pair], answer_times=times, frozen=frozen)

    def test_same_service_pair_gets_same_day_with_other_people_preserved(self):
        from bot.member_together import assigned_days
        data = self.data({p: [0, 1] for p in "ABCD"}, needed={"Task": 2})
        plans, failures = self.solve({"S": data}, (("S", "A"), ("S", "B")))
        self.assertEqual(failures, [])
        self.assertTrue(assigned_days(plans["S"], "A"))
        self.assertEqual(assigned_days(plans["S"], "A"), assigned_days(plans["S"], "B"))
        self.assertEqual(plans["S"].covered_required(), 4)

    def test_cross_service_and_latest_answer_priority(self):
        from bot.member_together import assigned_days
        one = self.data({"A": [0, 1], "X": [0, 1]})
        two = self.data({"B": [0, 1], "Y": [0, 1]})
        plans, failures = self.solve({"S": one, "T": two}, (("S", "A"), ("T", "B")),
                                    {("S", "A"): "2026-12-01", ("T", "B"): "2026-12-02"})
        self.assertEqual(failures, [])
        self.assertEqual(assigned_days(plans["S"], "A"), assigned_days(plans["T"], "B"))
        for plan in plans.values():
            self.assertEqual(plan.covered_required(), 2)

    def test_last_response_selects_its_preferred_day_when_both_are_allowed(self):
        from bot.schedule_planner import build_plan
        from bot.member_together import coordinate, assigned_days
        one = self.data({"A": [0, 1], "X": [0, 1]})
        two = self.data({"B": [0, 1], "Y": [0, 1]})
        inputs = {"S": one, "T": two}
        plans = {s: build_plan(data) for s, data in inputs.items()}
        pair = (("S", "A"), ("T", "B"))
        preferences = {pair[0]: frozenset({one.dates[0]}), pair[1]: frozenset({two.dates[1]})}
        for later, earlier, expected in ((pair[1], pair[0], one.dates[1]),
                                         (pair[0], pair[1], one.dates[0])):
            result, failures = coordinate(plans, inputs, [pair], preferred_days=preferences,
                                          answer_times={earlier: "2026-12-01", later: "2026-12-02"})
            self.assertEqual(failures, [])
            for service, person in pair:
                self.assertEqual(assigned_days(result[service], person), frozenset({expected}))

    def test_silent_follows_respondent(self):
        from bot.member_together import assigned_days
        one = self.data({"A": [1], "X": [0]})
        two = self.data({"B": [0, 1], "Y": [0, 1]})
        plans, failures = self.solve({"S": one, "T": two}, (("S", "A"), ("T", "B")),
                                    {("S", "A"): "2026-12-01"})
        self.assertEqual(failures, [])
        self.assertEqual(assigned_days(plans["S"], "A"), assigned_days(plans["T"], "B"))
        self.assertEqual(assigned_days(plans["T"], "B"), frozenset({one.dates[1]}))

    def test_incompatible_answers_preserve_independent_assignments(self):
        from bot.schedule_planner import build_plan
        one = self.data({"A": [0], "X": [1]})
        two = self.data({"B": [1], "Y": [0]})
        plans, failures = self.solve({"S": one, "T": two}, (("S", "A"), ("T", "B")))
        self.assertEqual(len(failures), 1)
        self.assertEqual(plans["S"].slots, build_plan(one).slots)
        self.assertEqual(plans["T"].slots, build_plan(two).slots)

    def test_common_day_can_be_chosen_inside_flexible_window(self):
        from dataclasses import replace
        from datetime import timedelta
        from bot.member_together import assigned_days
        one = self.data({"A": [0], "X": [1]})
        two = self.data({"B": [0], "Y": [1]})
        sunday = one.dates[0]
        one = replace(one, slot_dates={(sunday, "Task", "A"): sunday - timedelta(days=1)},
                      slot_windows={(sunday, "Task", "A"): (sunday - timedelta(days=1), sunday + timedelta(days=1))},
                      availability={"A": frozenset({(sunday - timedelta(days=1), "Task")})})
        plans, failures = self.solve({"S": one, "T": two}, (("S", "A"), ("T", "B")))
        self.assertEqual(failures, [])
        self.assertEqual(assigned_days(plans["S"], "A"), frozenset({sunday}))
        self.assertEqual(assigned_days(plans["T"], "B"), frozenset({sunday}))

    def test_different_actual_days_do_not_count_as_together(self):
        from dataclasses import replace
        from datetime import timedelta
        one = self.data({"A": [0, 1]})
        two = self.data({"B": [0, 1]})
        two = replace(two, slot_dates={(day, "Task", "B"): day + timedelta(days=1) for day in two.dates})
        _, failures = self.solve({"S": one, "T": two}, (("S", "A"), ("T", "B")))
        self.assertEqual(len(failures), 1)

    def test_optional_pair_seat_does_not_raise_other_dates_minimum(self):
        from dataclasses import replace
        from bot.schedule_planner import Plan
        from bot.member_together import coordinate
        data = self.data({p: [0, 1] for p in "ABCD"})
        data = replace(data, extra={"Task": 1})
        first, second = data.dates
        baseline = Plan({(first, "Task"): ["A"], (second, "Task"): ["C"]}, data.needed)
        result, failures = coordinate({"S": baseline}, {"S": data}, [(("S", "A"), ("S", "B"))],
                                      preferred_days={("S", "B"): frozenset({first})})
        self.assertEqual(failures, [])
        self.assertEqual(set(result["S"].slots[(first, "Task")]), {"A", "B"})
        self.assertEqual(len(result["S"].slots[(second, "Task")]), 1)

    def test_pair_preserves_dependent_duty_on_the_same_day(self):
        from dataclasses import replace
        from bot.member_together import assigned_days
        data = self.data({"A": [0, 1], "B": [0, 1]},
                         needed={"Task": 2, "Duty": 1},
                         tasks={"A": ["Task", "Duty"], "B": ["Task"]})
        data = replace(data, dependencies={"Duty": ("Task",)})
        plans, failures = self.solve({"S": data}, (("S", "A"), ("S", "B")))
        self.assertEqual(failures, [])
        self.assertEqual(plans["S"].covered_required(), 6)
        self.assertEqual(assigned_days(plans["S"], "A"), assigned_days(plans["S"], "B"))
        for day in data.dates:
            self.assertEqual(plans["S"].slots[(day, "Duty")], ["A"])

    def test_multiple_shared_dates_are_used_when_coverage_requires_them(self):
        from bot.member_together import assigned_days
        one = self.data({"A": [0, 1]})
        two = self.data({"B": [0, 1]})
        plans, failures = self.solve({"S": one, "T": two}, (("S", "A"), ("T", "B")))
        self.assertEqual(failures, [])
        self.assertEqual(assigned_days(plans["S"], "A"), frozenset(one.dates))
        self.assertEqual(assigned_days(plans["T"], "B"), frozenset(two.dates))

    def test_published_partner_is_never_changed(self):
        from bot.schedule_planner import Plan
        from bot.member_together import assigned_days
        one = self.data({"A": [0, 1], "X": [0, 1]})
        two = self.data({"B": [0, 1], "Y": [0, 1]})
        frozen = Plan({(two.dates[0], "Task"): ["Y"], (two.dates[1], "Task"): ["B"]}, two.needed)
        before = {k: list(v) for k, v in frozen.slots.items()}
        plans, failures = self.solve({"S": one, "T": two}, (("S", "A"), ("T", "B")), frozen={"T": frozen})
        self.assertEqual(failures, [])
        self.assertEqual(assigned_days(plans["S"], "A"), assigned_days(frozen, "B"))
        self.assertEqual(frozen.slots, before)
        self.assertIs(plans["T"], frozen)

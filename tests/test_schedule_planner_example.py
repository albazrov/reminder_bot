"""Executable example for docs/SCHEDULE_PLANNER_MODEL.md; synthetic people only."""
from datetime import date, timedelta
import unittest

from bot.member_together import assigned_days, coordinate, _valid
from bot.schedule_planner import PlanInput, build_plan


def example_inputs():
    weeks = tuple(date(2027, 1, n) for n in (3, 10, 17))
    tasks = {
        "A": {"Team"}, "B": {"Lead"}, "C": {"Team", "Duty"},
        "D": {"Team", "Duty"}, "E": {"Lead", "Duty"},
        "F": {"Team"}, "G": {"Team"}, "H": {"Pastry"}, "Z": {"Pastry"},
    }
    free = {p: frozenset(weeks) for p in tasks}
    free.update(A=frozenset((weeks[0], weeks[2])), B=frozenset((weeks[2],)),
                C=frozenset(weeks[:2]))
    kitchen = PlanInput(
        dates=weeks, needed={"Lead": 1, "Team": 2, "Duty": 1, "Pastry": 1},
        extra={"Team": 1}, dependencies={"Duty": ("Lead", "Team")},
        tasks={p: frozenset(t) for p, t in tasks.items()}, free=free,
        unavailable={"D": frozenset((weeks[0],))},
        slot_dates={(w, t, p): w - timedelta(days=2) if t == "Pastry" else w
                    for p, duties in tasks.items() for t in duties for w in weeks},
        limits={p: (0, 1) if p in {"A", "B"} else (0, 2) for p in tasks},
        last_served={"E": date(2026, 12, 27), "F": date(2026, 12, 20)},
        task_difficulty={"Lead": 3, "Team": 1, "Duty": 1, "Pastry": 2},
    )
    order = PlanInput(
        dates=weeks, needed={"Role": 1},
        tasks={p: frozenset(("Role",)) for p in ("P", "Q", "R")},
        free={"P": frozenset((weeks[1],)), "Q": frozenset(weeks), "R": frozenset(weeks)},
        limits={p: (0, 1) for p in ("P", "Q", "R")},
    )
    inputs = {"Kitchen": kitchen, "Order": order}
    pairs = [(("Kitchen", "A"), ("Kitchen", "B")), (("Kitchen", "C"), ("Order", "P"))]
    times = {("Kitchen", "A"): "2026-12-20T10:00:00Z", ("Kitchen", "B"): "2026-12-20T11:00:00Z",
             ("Order", "P"): "2026-12-20T12:00:00Z"}
    return inputs, pairs, times


def calculate_example():
    inputs, pairs, times = example_inputs()
    initial = {s: build_plan(data) for s, data in inputs.items()}
    coordinated, failures = coordinate(initial, inputs, pairs, answer_times=times)
    return inputs, initial, coordinated, failures


class DocumentedPlannerExampleTest(unittest.TestCase):
    def test_documented_complex_example_preserves_constraints_and_coverage(self):
        inputs, initial, plans, failures = calculate_example()
        self.assertEqual(failures, [])
        self.assertEqual(assigned_days(plans["Kitchen"], "A"), frozenset((date(2027, 1, 17),)))
        self.assertEqual(assigned_days(plans["Kitchen"], "B"), assigned_days(plans["Kitchen"], "A"))
        self.assertEqual(assigned_days(plans["Kitchen"], "C"), frozenset((date(2027, 1, 10),)))
        self.assertEqual(assigned_days(plans["Order"], "P"), assigned_days(plans["Kitchen"], "C"))
        self.assertEqual(plans["Kitchen"].covered_required(), 15)
        self.assertEqual(plans["Order"].covered_required(), 3)
        self.assertEqual(plans["Kitchen"].covered_required(), initial["Kitchen"].covered_required())
        self.assertNotIn(date(2027, 1, 3), assigned_days(plans["Kitchen"], "D"))
        self.assertTrue(_valid(plans["Kitchen"], inputs["Kitchen"]))
        self.assertTrue(_valid(plans["Order"], inputs["Order"]))
        for (week, task), people in plans["Kitchen"].slots.items():
            if task == "Pastry":
                for person in people:
                    self.assertEqual(plans["Kitchen"].slot_dates[(week, task, person)].weekday(), 4)

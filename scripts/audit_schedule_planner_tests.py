#!/usr/bin/env python3
"""Run planner-related tests and count canonical public-entry inputs, not inner trials."""
from __future__ import annotations

import dataclasses
from datetime import date, datetime, timezone
import hashlib
import inspect
import json
from pathlib import Path
import subprocess
import sys
import unittest
from collections import Counter

MODULES = (
    "tests.test_schedule_planner", "tests.test_member_together", "tests.test_readiness",
    "tests.test_schedule_plan", "tests.test_schedule_planner_example",
)


def canonical(value):
    if dataclasses.is_dataclass(value):
        return {f.name: canonical(getattr(value, f.name)) for f in dataclasses.fields(value) if f.init}
    if isinstance(value, dict):
        return sorted(((canonical(k), canonical(v)) for k, v in value.items()), key=repr)
    if isinstance(value, (set, frozenset)):
        return sorted(map(canonical, value), key=repr)
    if isinstance(value, (list, tuple)):
        return list(map(canonical, value))
    if isinstance(value, date):
        return value.isoformat()
    return value


def digest(value):
    raw = json.dumps(canonical(value), sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(raw).hexdigest()


def test_ids(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from test_ids(test)
        else:
            yield test.id()


def main():
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    from bot import member_together, schedule_planner

    output = root / ".tmp" / "tests"
    output.mkdir(parents=True, exist_ok=True)
    suite = unittest.defaultTestLoader.loadTestsFromNames(MODULES)
    method_counts = Counter(".".join(name.split(".")[:2]) for name in test_ids(suite))
    original_build, original_coordinate = schedule_planner.build_plan, member_together.coordinate
    seen, by_test, calls, pair_scenarios = {}, {}, Counter(), set()
    current = [None]

    def record(data, caller):
        key = digest(data)
        seen.setdefault(key, dict(people=len(data.tasks), tasks=len(data.needed), weeks=len(data.dates)))
        calls[caller] += 1
        by_test.setdefault(current[0], set()).add(key)

    def audited_build(data):
        frame = inspect.currentframe().f_back
        caller = frame.f_globals.get("__name__", "")
        if caller.startswith("tests.") or caller == "bot.readiness" and frame.f_code.co_name == "summarize":
            record(data, caller)
        del frame
        return original_build(data)

    def audited_coordinate(plans, inputs, pairs, **kwargs):
        frame = inspect.currentframe().f_back
        caller = frame.f_globals.get("__name__", "")
        if caller.startswith("tests.") or caller == "bot.member_together" and frame.f_code.co_name == "reconcile":
            for data in inputs.values():
                record(data, caller + ":coordinate")
            pair_scenarios.add(digest((plans, inputs, pairs, kwargs)))
        del frame
        return original_coordinate(plans, inputs, pairs, **kwargs)

    patched = []
    for name, module in tuple(sys.modules.items()):
        if name.startswith(("bot.", "tests.")) and module:
            for key, value in tuple(vars(module).items()):
                replacement = audited_build if value is original_build else audited_coordinate if value is original_coordinate else None
                if replacement is not None:
                    patched.append((module, key, value))
                    setattr(module, key, replacement)

    class Result(unittest.TextTestResult):
        def startTest(self, test):
            current[0] = test.id()
            super().startTest(test)

    try:
        with (output / "planner-inventory-tests.log").open("w") as stream:
            result = unittest.TextTestRunner(stream=stream, resultclass=Result).run(suite)
    finally:
        for module, key, value in patched:
            setattr(module, key, value)
    try:
        revision = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
        dirty = bool(subprocess.check_output(["git", "-C", str(root), "status", "--porcelain"], text=True))
    except (OSError, subprocess.SubprocessError):
        revision, dirty = None, None
    report = dict(
        observed_at=datetime.now(timezone.utc).isoformat(), revision=revision, working_tree_dirty=dirty,
        test_methods=result.testsRun, test_methods_by_module=dict(method_counts),
        failures=len(result.failures), errors=len(result.errors), skipped=len(result.skipped),
        input_calls=sum(calls.values()), unique_serialized_initial_inputs=len(seen),
        unique_coordinator_scenarios=len(pair_scenarios), methods_with_planner_inputs=len(by_test),
        max_input={key: max((v[key] for v in seen.values()), default=0) for key in ("people", "tasks", "weeks")},
        calls_by_caller=dict(calls), per_test_distinct_inputs={k: len(v) for k, v in sorted(by_test.items())},
        methodology="Capture build_plan from tests/readiness.summarize and coordinate from tests/reconcile; exclude internal reservations. Canonical PlanInput init fields exclude cache. Renaming equivalence is not removed; these are not random trials.",
    )
    target = output / "planner-test-inventory.json"
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "per_test_distinct_inputs"}, ensure_ascii=False, indent=2))
    print("Report:", target)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())

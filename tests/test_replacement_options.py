import tempfile
import unittest
from datetime import date
from pathlib import Path

from bot import schedule_plan, together_approval
from bot.excel_parser import ServiceAssignment, ServiceEvent
from bot.replacement_options import build_options
from bot.service_registry import ServiceRegistry


FIRST = date(2026, 12, 20)
SECOND = date(2026, 12, 27)
HEAD, TEAM, DUTY = "старший", "в смене", "Скатерти"


class ReplacementOptionsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.r = ServiceRegistry(Path(folder.name) / "registry.sqlite3")
        self.r.initialize(1001, -10001)
        for service in ("sound", "kitchen"):
            self.r.set_service_enabled(1001, service, True)
        self.r.add_service_task(1001, "kitchen", DUTY)
        for index, name in enumerate("ABCDE", 501):
            tasks = [HEAD, TEAM] + ([DUTY] if name != "E" else [])
            self.r.bind_service_member(1001, "kitchen", name, index, tasks=tasks)
        self.events = []

    def save(self, left, right, *, mode="preferred", anchors=(HEAD,), team=None):
        self.r.set_task_dependency(1001, "kitchen", DUTY, list(anchors), mode=mode)
        slots = {}
        for day, head, holder in [(FIRST, "A", left), (SECOND, "B", right)]:
            row = {HEAD: [head], DUTY: [holder] if holder else []}
            if team:
                row[TEAM] = [team]
            slots[day.isoformat()] = row
        self.approve("kitchen", slots)
        self.events = schedule_plan.plan_events(
            self.r.get_schedule_plan("kitchen", "2026-12"), self.r.readiness_people("kitchen"),
        )

    def approve(self, service, slots):
        month = next(iter(slots))[:7]
        self.r.save_schedule_draft(
            service, month, run_id=None, dates=list(slots), tasks=self.r.plan_tasks(service),
            slots=slots, last_served={},
        )
        warnings = self.r.task_assignment_warnings(service, slots, complete=True, month=month)
        self.r.approve_schedule_plan(1001, service, month, slots, chat_id=None,
                                     message_id=None, acknowledged_warnings=warnings)

    def options(self, task=HEAD, old="A", new="B"):
        person = next(p for p in self.r.readiness_people("kitchen") if p["name"] == new)
        return build_options(self.r, "kitchen", FIRST, task, old, person, self.events)

    def test_two_date_swap_improves_only_the_three_relevant_pairs(self):
        for left, right, count, after in [
            ("A", "B", 2, 0), ("A", "C", 2, 1), ("C", "B", 2, 1),
            ("B", "A", 0, None), ("B", "C", 1, None), ("C", "A", 1, None),
            ("C", "D", 2, None), ("A", "A", 1, None), ("B", "B", 1, None),
            ("C", "C", 2, None),
        ]:
            with self.subTest(left=left, right=right):
                self.save(left, right)
                group = [o for o in self.options() if o["swap_date"] == SECOND]
                self.assertEqual(len(group), 1 if after is None else 2)
                self.assertEqual(len(group[0]["warnings"]), count)
                self.assertEqual(group[0]["duty_before"], {FIRST: left, SECOND: right})
                self.assertTrue(all(not o["error"] for o in group), group[0]["error"])
                if after is not None:
                    self.assertEqual(len(group[1]["warnings"]), after)
                    self.assertEqual(
                        [(c["event_date"], c["task"], c["old_name"], c["substitute"]["name"])
                         for c in group[1]["changes"]],
                        [(FIRST, HEAD, "A", "B"), (SECOND, HEAD, "B", "A"),
                         (FIRST, DUTY, left, right), (SECOND, DUTY, right, left)],
                    )
                    if after:
                        expected = FIRST if left == "A" else SECOND
                        self.assertIn(expected.strftime("%d.%m"), group[1]["warnings"][0])

    def test_vacancy_and_third_party_never_moved(self):
        for left, right in [("A", ""), ("B", ""), ("C", ""), ("", "A"),
                            ("", "B"), ("", "C"), ("", "")]:
            with self.subTest(left=left, right=right):
                self.save(left, right)
                options = self.options()
                group = [o for o in options if o["swap_date"]]
                self.assertEqual(len(group), 1)
                self.assertEqual(group[0]["duty_before"], {FIRST: left, SECOND: right})
                self.assertEqual(sum("не назначен" in w for w in group[0]["warnings"]),
                                 [left, right].count(""))
                self.assertEqual(len([o for o in options if not o["swap_date"]]),
                                 2 if left == "A" else 1)

    def test_single_day_without_duty_skill_preserves_keep_choice(self):
        self.save("A", "B")
        keep, transfer = self.options(new="E")
        self.assertIsNone(keep["error"])
        self.assertIn("допуска", transfer["error"])
        self.assertEqual(len(keep["changes"]), 1)
        self.assertFalse(self.r.list_replacements("kitchen", FIRST.isoformat()))

    def test_stale_first_day_blocks_saved_choice_and_suppresses_swaps(self):
        self.save("A", "B")
        previous = self.options()
        self.assertEqual(self.options(), previous)
        self.r.set_replacement("kitchen", FIRST.isoformat(), HEAD, "A", "C", 503, "", "admin", 1001)
        blocked, = self.options()
        self.assertIn("изменилось", blocked["error"])
        self.assertEqual(previous[0]["changes"][0]["expected_assignments"][HEAD], ["A"])

    def test_duplicate_assignment_blocks_both_options(self):
        self.save("A", "B")
        rows = {FIRST.isoformat(): {HEAD: ["A", "B"], DUTY: ["A"]}}
        self.approve("kitchen", rows)
        self.events = schedule_plan.plan_events(
            self.r.get_schedule_plan("kitchen", "2026-12"), self.r.readiness_people("kitchen"),
        )
        options = self.options()
        self.assertTrue(all("уже назначен" in item["error"] for item in options))

    def test_required_and_legacy_validate_whole_exchange(self):
        for mode in ("required", None):
            with self.subTest(mode=mode):
                self.save("A", "B", mode=mode)
                keep, transfer, swap_only, swap_both = self.options()
                self.assertIn("не входит", keep["error"])
                self.assertIn("не входит", swap_only["error"])
                self.assertIsNone(transfer["error"])
                self.assertIsNone(swap_both["error"])

    def test_other_anchor_covers_holder_and_conflicting_role_blocks_substitute(self):
        self.save("C", "C", anchors=(HEAD, TEAM), team="C")
        one, swap = self.options()
        self.assertFalse(one["warnings"] or swap["warnings"])
        self.assertIsNone(swap["error"])
        self.assertIn("разными", self.options(new="C")[0]["error"])

    def test_no_link_changes_only_selected_task(self):
        self.save("A", "B", anchors=())
        single, swap = self.options()
        self.assertIsNone(single["duty"])
        self.assertIsNone(swap["duty"])
        self.assertEqual([c["task"] for c in swap["changes"]], [HEAD, HEAD])

    def test_direct_duty_change_never_moves_main_role(self):
        self.save("A", "B")
        one, swap = self.options(task=DUTY)
        self.assertIsNone(one["duty"])
        self.assertEqual([c["task"] for c in swap["changes"]], [DUTY, DUTY])
        self.assertEqual(len(swap["warnings"]), 2)

    def test_existing_replacement_uses_telegram_identity_and_preserves_saved_spelling(self):
        self.save("A", "B")
        self.r.set_replacement("kitchen", SECOND.isoformat(), HEAD,
                               "B", "Подмена", 503, "", "admin", 1001)
        self.events[1] = ServiceEvent("kitchen", SECOND, (
            ServiceAssignment(HEAD, "Подмена"), ServiceAssignment(DUTY, "B"),
        ))
        self.assertFalse(any(o["swap_date"] for o in self.options()))
        group = [o for o in self.options(new="C") if o["swap_date"]]
        self.assertTrue(group)
        self.assertEqual(group[0]["changes"][1]["old_name"], "Подмена")
        self.assertEqual(group[0]["changes"][1]["old_key"], "C")
        self.assertIsNone(group[0]["error"])

    def test_second_month_uses_its_approved_rules_and_allows_multiple_choices(self):
        self.save("A", "B")
        self.r.set_task_dependency(1001, "kitchen", DUTY, [HEAD], mode="required")
        later = date(2027, 1, 3)
        self.approve("kitchen", {later.isoformat(): {HEAD: ["B"], DUTY: ["B"]}})
        self.events.insert(0, ServiceEvent("kitchen", later, (
            ServiceAssignment(HEAD, "B"), ServiceAssignment(DUTY, "B"),
        )))
        options = self.options()
        self.assertEqual([o["swap_date"] for o in options if not o["duty_changed"]],
                         [None, SECOND, later])
        self.assertIsNone(options[2]["error"])
        self.assertIn("не входит", options[-2]["error"])
        self.assertIsNone(options[-1]["error"])
        check = together_approval.check_replacements(self.r, "kitchen", options[-1]["changes"])
        self.assertTrue({"2026-12", "2027-01"} <= check.revisions.keys())

    def test_together_checks_final_dates_for_third_holder(self):
        self.save("C", "B")
        task = self.r.list_service_tasks("sound")[0]["name"]
        self.r.set_service_task_day(1001, "sound", task, 0)
        self.r.bind_service_member(1001, "sound", "Peer", 601, tasks=[task])
        self.r.set_member_together(1001, "kitchen", "C", "sound", "Peer")
        self.approve("sound", {FIRST.isoformat(): {task: ["Peer"]}})
        changes = self.options()[-1]["changes"]
        check = together_approval.check_replacements(self.r, "kitchen", changes)
        self.assertEqual(len(check.warnings), 1)
        self.assertIn("После замены: 27.12.2026", check.warnings[0])
        self.approve("sound", {SECOND.isoformat(): {task: ["Peer"]}})
        self.assertFalse(together_approval.check_replacements(self.r, "kitchen", changes).warnings)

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

    def test_aliases_share_pair_occupancy_change_and_removal(self):
        r = self.registry
        task = r.list_service_tasks("sound")[0]["name"]
        r.bind_service_member(1001, "sound", "A2", 111, tasks=[task])
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        self.assertEqual(r.member_together("sound", "A2"), r.member_together("sound", "A"))
        with self.assertRaises(ValueError):
            r.set_member_together(1001, "kitchen", "D", "sound", "A2")
        r.set_member_together(1001, "sound", "A2", "kitchen", "D")
        self.assertIsNone(r.member_together("kitchen", "C"))
        self.assertEqual(r.member_together("sound", "A")["name"], "D")
        r.set_member_together(1001, "sound", "A")
        self.assertIsNone(r.member_together("sound", "A2"))
        self.assertIsNone(r.member_together("kitchen", "D"))

    def test_rebound_alias_cannot_silently_remove_unconfirmed_second_pair(self):
        r = self.registry
        task = r.list_service_tasks("sound")[0]["name"]
        r.bind_service_member(1001, "sound", "A2", 555, tasks=[task])
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        r.set_member_together(1001, "sound", "A2", "kitchen", "D")
        expected = r.member_together("sound", "A")
        # A legacy binding could merge aliases that already had different partners.
        with r._connection() as db:
            db.execute("UPDATE service_members SET telegram_id=111 WHERE service_id='sound' AND name='A2'")
        before = r.list_member_together("sound")
        for peer, name in ((None, None), ("sound", "B")):
            with self.subTest(peer=peer), self.assertRaisesRegex(ValueError, "разные пары"):
                r.set_member_together(1001, "sound", "A", peer, name, expected_peer=expected)
            self.assertEqual(r.list_member_together("sound"), before)
            self.assertIn({"name": "D", "peer_service_id": "sound", "peer_name": "A2"},
                          r.list_member_together("kitchen"))
        for service, name in (("sound", "A"), ("sound", "A2"), ("kitchen", "C"), ("kitchen", "D")):
            with self.subTest(service=service, name=name), self.assertRaisesRegex(ValueError, "разные пары"):
                r.member_together(service, name)

        r.bind_service_member(1001, "sound", "A2", 555, tasks=[task])
        for name, peer in (("A", "C"), ("A2", "D")):
            self.assertEqual(r.member_together("sound", name)["name"], peer)
            self.assertEqual(r.member_together("kitchen", peer)["name"], name)

    def test_conflicting_bind_keeps_both_pairs_and_task_contacts(self):
        r = self.registry
        task = r.list_service_tasks("sound")[0]["name"]
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        r.set_member_together(1001, "sound", "B", "kitchen", "D")
        before = r.list_responsible_contacts(1001, "sound")
        self.assertEqual({(item["name"], item["telegram_id"]) for item in before}, {("A", 111), ("B", 222)})
        for method in ("bind_service_member", "set_responsible_contact"):
            with self.subTest(method=method):
                with self.assertRaisesRegex(ValueError, "разные пары"):
                    if method == "bind_service_member":
                        r.bind_service_member(1001, "sound", "B", 111, tasks=[task])
                    else:
                        r.set_responsible_contact(1001, "sound", task, "B", 111)
                self.assertEqual(r.list_responsible_contacts(1001, "sound"), before)
                self.assertEqual({p["name"]: p["telegram_id"] for p in r.list_service_members("sound")},
                                 {"A": 111, "B": 222})
                for name, peer in (("A", "C"), ("B", "D")):
                    self.assertEqual(r.member_together("sound", name)["name"], peer)
                    self.assertEqual(r.member_together("kitchen", peer)["name"], name)

    def test_unpaired_alias_can_join_an_identity_with_one_pair(self):
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        r.bind_service_member(1001, "sound", "A2", 111)
        r.set_responsible_contact(1001, "sound", "другая задача", "A3", 111)
        for alias in ("A2", "A3"):
            self.assertEqual(r.member_together("sound", alias), {"service_id": "kitchen", "name": "C"})

    def test_rebinding_pair_to_one_account_is_reported_at_both_ends(self):
        r = self.registry
        for service, name, original in (("sound", "B", 222), ("kitchen", "C", 333)):
            with self.subTest(service=service):
                task = r.list_service_tasks(service)[0]["name"]
                r.set_member_together(1001, "sound", "A", service, name)
                r.bind_service_member(1001, service, name, 111, tasks=[task])
                for endpoint in (("sound", "A"), (service, name)):
                    with self.assertRaisesRegex(ValueError, "одному аккаунту Telegram"):
                        r.member_together(*endpoint)
                r.bind_service_member(1001, service, name, original, tasks=[task])
                self.assertEqual(r.member_together("sound", "A"), {"service_id": service, "name": name})

    def test_peer_setting_restored_still_invalidates_revision(self):
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        task = r.list_service_tasks("kitchen")[0]["name"]
        r.set_service_task_day(1001, "kitchen", task, 0)
        before = r.together_revision("sound", "2027-01")
        self.assertEqual(before, r.together_revision("sound", "2027-01"))
        r.set_service_task_day(1001, "kitchen", task, 1)
        r.set_service_task_day(1001, "kitchen", task, 0)
        self.assertNotEqual(before, r.together_revision("sound", "2027-01"))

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

    def test_roster_removal_preserves_pair_until_last_alias_and_checks_peer_rights(self):
        r = self.registry
        r.add_service_admin(1001, "sound", 2002)
        r.bind_service_member(1001, "sound", "A2", 111)
        r.bind_service_member(1001, "sound", "A3", 111)
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        for removed, survivor in (("A3", "A"), ("A", "A2")):
            r.remove_service_member(2002, "sound", removed)
            self.assertEqual(r.member_together("sound", survivor), {"service_id": "kitchen", "name": "C"})
            self.assertEqual(r.member_together("kitchen", "C"), {"service_id": "sound", "name": survivor})
        before = r.list_service_members("sound")
        with self.assertRaises(PermissionError):
            r.remove_service_member(2002, "sound", "A2")
        self.assertEqual(r.list_service_members("sound"), before)
        self.assertEqual(r.member_together("kitchen", "C")["name"], "A2")
        r.remove_service_member(2002, "sound", "B")
        r.add_service_admin(1001, "kitchen", 2002)
        r.remove_service_member(2002, "sound", "A2")
        self.assertIsNone(r.member_together("kitchen", "C"))

    def test_same_service_pair_survives_roster_alias_removal(self):
        r = self.registry
        r.bind_service_member(1001, "sound", "A2", 111)
        r.set_member_together(1001, "sound", "B", "sound", "A")
        r.remove_service_member(1001, "sound", "A")
        self.assertEqual(r.member_together("sound", "B")["name"], "A2")
        self.assertEqual(r.member_together("sound", "A2")["name"], "B")

    def test_legacy_equivalent_pairs_do_not_overwrite_the_surviving_pair(self):
        r = self.registry
        r.bind_service_member(1001, "sound", "A2", 555)
        r.bind_service_member(1001, "kitchen", "C2", 666)
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        r.set_member_together(1001, "sound", "A2", "kitchen", "C2")
        with r._connection() as db:
            db.execute("UPDATE service_members SET telegram_id=111 WHERE service_id='sound' AND name='A2'")
            db.execute("UPDATE service_members SET telegram_id=333 WHERE service_id='kitchen' AND name='C2'")
        r.remove_service_member(1001, "sound", "A")
        self.assertEqual(r.member_together("sound", "A2")["name"], "C2")
        self.assertEqual(r.member_together("kitchen", "C")["name"], "A2")
        self.assertEqual(len(r.list_member_together("kitchen")), 1)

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

    def test_rebound_self_pair_keeps_independent_plan_and_warns_once(self):
        from bot import readiness
        r = self.registry
        task = r.list_service_tasks("sound")[0]["name"]
        r.set_member_together(1001, "sound", "A", "sound", "B")
        r.bind_service_member(1001, "sound", "B", 111, tasks=[task])
        run = self.make_runs()["sound"]
        independent = readiness.summarize(r, run, assume_free=True, with_together=False)
        actual = readiness.summarize(r, run, assume_free=True)
        self.assertEqual(actual.plan.slots, independent.plan.slots)
        self.assertEqual(len(actual.together_notes), 1)
        self.assertIn("одному аккаунту Telegram", actual.together_notes[0])

    def test_frozen_peer_reads_replacements_for_its_source_week(self):
        from unittest.mock import patch
        from bot import readiness, schedule_plan
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        task = r.plan_tasks("sound")[0]
        for service in ("sound", "kitchen"):
            r.set_service_task_day(1001, service, r.plan_tasks(service)[0]["name"], 0)
        slots = {"2027-01-10": {task["name"]: ["A"]}}
        r.save_schedule_draft("sound", "2027-01", run_id=None, dates=list(slots),
                              tasks=[{**task, "day": 0}], slots=slots, last_served={})
        r.approve_schedule_plan(1001, "sound", "2027-01", slots, chat_id=None, message_id=None)
        r.set_replacement("sound", "2027-01-10", task["name"], "A", "B", 222, "", "admin", 1001)
        with patch.object(r, "list_replacements", wraps=r.list_replacements) as lookup:
            result = readiness.summarize(r, schedule_plan.free_run("kitchen", 2027, 1), assume_free=True)
        self.assertTrue(result.together_notes)
        calls = [call for call in lookup.call_args_list if call.args[:2] == ("sound", "2027-01-10")]
        self.assertTrue(calls)
        self.assertTrue(all(call.kwargs.get("source_sunday") == "2027-01-10" for call in calls))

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

    def test_auto_uses_manual_unapproved_peer_date_without_rewriting_peer(self):
        from bot import readiness, schedule_plan
        from bot.member_together import assigned_days
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        task = r.plan_tasks("sound")[0]
        r.set_service_task_day(1001, "sound", task["name"], 0)
        r.set_service_task_day(1001, "kitchen", r.plan_tasks("kitchen")[0]["name"], 0)
        r.save_schedule_draft("sound", "2027-01", run_id=None, dates=["2027-01-03", "2027-01-10"],
                              tasks=[{**task, "day": 0}], slots={"2027-01-03": {task["name"]: ["A"]}}, last_served={})
        r.set_schedule_slots(1001, "sound", "2027-01", {"2027-01-10": {task["name"]: ["A"]}})
        before = r.get_schedule_plan("sound", "2027-01")
        self.assertTrue(before["edited"])
        self.assertIsNone(before["approved"])
        summary = readiness.summarize(r, schedule_plan.free_run("kitchen", 2027, 1), assume_free=True)
        self.assertEqual(assigned_days(summary.plan, "C"), frozenset({date(2027, 1, 10)}))
        self.assertEqual(summary.together_notes, [])
        self.assertEqual(r.get_schedule_plan("sound", "2027-01"), before)

    def test_frozen_peer_keeps_calendar_when_next_month_changes_mode(self):
        from bot import identity_rehearsal, mini_app, readiness, schedule_plan
        from bot.member_together import assigned_days

        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        identity_rehearsal.prepare_test_catalog(r)
        task = r.plan_tasks("sound")[0]
        r.set_service_task_day(1001, "sound", task["name"], 0)
        r.set_service_task_day(1001, "kitchen", r.plan_tasks("kitchen")[0]["name"], 0)
        days = ["2027-01-03", "2027-01-10"]
        slots = {days[0]: {task["name"]: []}, days[1]: {task["name"]: ["A"]}}
        r.save_schedule_draft("sound", "2027-01", run_id=None, dates=days, slots=slots, last_served={},
                              tasks=[{**task, "day": 0, "skip_dates": days[:1]}])
        r.approve_schedule_plan(1001, "sound", "2027-01", slots, chat_id=None, message_id=None)
        info = mini_app.configuration(r, 1001, "sound", "2027-02", {"action": "info"})
        key = next(t["key"] for t in info["tasks"] if t["name"] == task["name"])
        mini_app.configuration(r, 1001, "sound", "2027-02", {
            "action": "calendar", "key": key, "version": info["version"],
            "frequency": "selected", "selected": ["2027-02-07"],
        })
        summary = readiness.summarize(r, schedule_plan.free_run("kitchen", 2027, 1), assume_free=True)
        self.assertEqual(assigned_days(summary.plan, "C"), frozenset({date(2027, 1, 10)}))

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

    def test_duplicate_vote_updates_username_observation_but_not_vote_time(self):
        from unittest.mock import patch
        r = self.registry
        run = self.make_runs()["sound"]
        with patch("bot.service_registry._utc_now", return_value="2026-12-01T09:00:00+00:00"):
            r.note_seen_username(333, "new")
        with patch("bot.service_registry._utc_now", return_value="2026-12-01T10:00:00+00:00"):
            r.record_readiness_answer("poll-sound", 111, "old", "", ["2027-01-03"])
        with patch("bot.service_registry._utc_now", return_value="2026-12-01T11:00:00+00:00"):
            r.note_seen_username(111, "other")
        with patch("bot.service_registry._utc_now", return_value="2026-12-01T12:00:00+00:00"):
            r.record_readiness_answer("poll-sound", 111, "new", "", ["2027-01-03"])
        self.assertEqual(r.known_telegram_id("new"), 111)
        self.assertEqual(r.list_readiness_answers(run["id"])[0]["answered_at"], "2026-12-01T10:00:00+00:00")

    def test_username_observation_migration_preserves_legacy_votes(self):
        r = self.registry
        run = self.make_runs()["sound"]
        r.record_readiness_answer("poll-sound", 111, "member", "", ["2027-01-03"])
        before = r.list_readiness_answers(run["id"])
        with r._connection() as db:
            db.execute("CREATE TABLE readiness_answers_legacy ("
                       "run_id INTEGER NOT NULL REFERENCES readiness_runs(id) ON DELETE CASCADE, "
                       "telegram_id INTEGER NOT NULL CHECK(telegram_id>0), username TEXT NOT NULL DEFAULT '', "
                       "full_name TEXT NOT NULL DEFAULT '', dates_json TEXT NOT NULL, answered_at TEXT NOT NULL, "
                       "PRIMARY KEY(run_id,telegram_id))")
            db.execute("INSERT INTO readiness_answers_legacy SELECT run_id, telegram_id, username, "
                       "full_name, dates_json, answered_at FROM readiness_answers")
            db.execute("DROP TABLE readiness_answers")
            db.execute("ALTER TABLE readiness_answers_legacy RENAME TO readiness_answers")
        r.initialize(1001, -10001)
        self.assertEqual(r.list_readiness_answers(run["id"]), before)
        self.assertEqual(r.known_telegram_id("member"), 111)

    def test_dependency_change_invalidates_related_revision(self):
        from bot.service_registry import StaleDraftRefresh
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        tasks = r.list_service_tasks("sound")
        duty, anchor = tasks[-1]["name"], tasks[0]["name"]
        for task in (duty, anchor):
            r.set_service_task_enabled(1001, "sound", task, True)
            r.set_service_task_day(1001, "sound", task, 0)
        r.set_task_dependency(1001, "sound", duty, [anchor])
        revision = r.together_revision("sound", "2027-01")
        r.set_task_dependency(1001, "sound", duty, [])
        self.assertNotEqual(revision, r.together_revision("sound", "2027-01"))
        with self.assertRaises(StaleDraftRefresh):
            r.save_schedule_draft("sound", "2027-01", run_id=None, dates=[], tasks=[],
                                  slots={}, last_served={}, expected_together=revision)

    def test_catalog_changed_before_summary_is_rejected(self):
        import asyncio
        import logging
        from unittest.mock import patch
        from bot import readiness, schedule_plan
        from bot.service_registry import StaleDraftRefresh
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        run = self.make_runs()["sound"]
        original = schedule_plan.summarize
        def changed(*args, **kwargs):
            task = r.list_service_tasks("sound")[0]["name"]
            r.set_service_task_day(1001, "sound", task, -4)
            return original(*args, **kwargs)
        with patch("bot.schedule_plan.summarize", side_effect=changed):
            with self.assertRaises(StaleDraftRefresh):
                asyncio.run(schedule_plan.build_draft(r, run, None, logging.getLogger("test-together")))
        self.assertIsNone(r.get_schedule_plan("sound", "2027-01"))

    def test_selected_period_start_is_saved_as_an_exact_day(self):
        import asyncio
        import logging
        from bot import schedule_plan
        r = self.registry
        r.set_service_enabled(1001, "office_cleaning", True)
        task = r.list_service_tasks("office_cleaning")[0]["name"]
        r.set_service_task_window(1001, "office_cleaning", task, 0, 2)
        for name, user in (("Office A", 555), ("Office spare", 666)):
            r.bind_service_member(1001, "office_cleaning", name, user, tasks=[task])
        r.set_member_together(1001, "office_cleaning", "Office A", "kitchen", "C")
        self.make_runs()
        r.record_readiness_answer("poll-kitchen", 333, "", "", ["2027-01-03"])
        plan = asyncio.run(schedule_plan.build_draft(
            r, schedule_plan.free_run("office_cleaning", 2027, 1), None, logging.getLogger("test-together")))
        person = next(p for p in r.readiness_people("office_cleaning") if p["name"] == "Office A")
        self.assertEqual(schedule_plan.specified_slot_offset(plan, person, "2027-01-03", task), 0)

    def test_overlapping_reverse_period_blocks_all_marked_days(self):
        import asyncio
        import logging
        from bot import readiness, schedule_plan
        from bot.member_together import positions
        r = self.registry
        r.set_service_enabled(1001, "office_cleaning", True)
        task = r.list_service_tasks("office_cleaning")[0]["name"]
        r.set_service_task_window(1001, "office_cleaning", task, -6, 6)
        r.bind_service_member(1001, "office_cleaning", "Office A", 555, tasks=[task])
        options = readiness.poll_options(r, "office_cleaning", 2027, 1)
        run = r.create_readiness_run("office_cleaning", "2027-01", status="open",
                                     dates=["2027-01-03", "2027-01-10", "2027-01-17", "2027-01-24", "2027-01-31"],
                                     options=options, reverse_poll=True, all_dates_option=True, poll_id="office")
        marked = readiness.answer_dates([0], options, reverse_poll=True, all_dates_option=True)
        r.record_readiness_answer("office", 555, "", "", marked)
        summary = readiness.summarize(r, run)
        key = next(p["key"] for p in summary.people if p["name"] == "Office A")
        self.assertIn((date(2027, 1, 9), task), summary.unavailable[key])
        self.assertNotIn(date(2027, 1, 9), positions(summary.plan_input, key))
        self.assertIn(date(2027, 1, 17), positions(summary.plan_input, key))
        self.assertIn(key, summary.plan.slots[(date(2027, 1, 10), task)])
        self.assertEqual(summary.plan.slot_dates[(date(2027, 1, 10), task, key)], date(2027, 1, 10))
        self.assertNotIn("2027-01-10", readiness.free_days(r, run, summary))
        plan = asyncio.run(schedule_plan.build_draft(
            r, run, None, logging.getLogger("test-together")))
        person = next(p for p in summary.people if p["key"] == key)
        self.assertEqual(schedule_plan.specified_slot_offset(plan, person, "2027-01-10", task), 0)

    def test_remaining_window_selection_does_not_move_fixed_days(self):
        from bot.readiness import _choose_window_dates
        from datetime import timedelta
        sunday = date(2027, 1, 10)
        slot = (sunday, "Task", "A")
        dates, availability = _choose_window_dates(
            {slot: sunday - timedelta(days=6)}, {},
            {"A": frozenset({(sunday - timedelta(days=6), "Task")})},
            {"A": frozenset({(sunday - timedelta(days=6), "Task")})},
        )
        self.assertEqual(dates[slot], sunday - timedelta(days=6))
        self.assertNotIn((sunday, "Task"), availability["A"])

    def test_duplicate_observation_does_not_invalidate_graph_revision(self):
        from unittest.mock import patch
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        self.make_runs()
        with patch("bot.service_registry._utc_now", return_value="2026-12-01T10:00:00+00:00"):
            r.record_readiness_answer("poll-sound", 111, "same", "", ["2027-01-03"])
        before = r.together_revision("sound", "2027-01")
        with patch("bot.service_registry._utc_now", return_value="2026-12-01T11:00:00+00:00"):
            r.record_readiness_answer("poll-sound", 111, "same", "", ["2027-01-03"])
        self.assertEqual(before, r.together_revision("sound", "2027-01"))

    def test_approved_replacement_removes_joint_confirmation(self):
        from bot import schedule_plan
        r = self.registry
        tasks = r.list_service_tasks("sound")[:2]
        one, two = (t["name"] for t in tasks)
        for task in (one, two):
            r.set_service_task_enabled(1001, "sound", task, True)
            r.set_service_task_day(1001, "sound", task, 0)
        r.set_service_member_tasks(1001, "sound", "B", [two])
        r.bind_service_member(1001, "sound", "Replacement", 777, tasks=[two])
        r.set_member_together(1001, "sound", "A", "sound", "B")
        people = r.readiness_people("sound")
        keys = {p["name"]: p["key"] for p in people}
        slots = {"2027-01-03": {one: [keys["A"]], two: [keys["B"]]}}
        catalog = [{"name": t, "needed": 1, "max": 1, "day": 0} for t in (one, two)]
        r.save_schedule_draft("sound", "2027-01", run_id=None, dates=list(slots),
                              tasks=catalog, slots=slots, last_served={})
        r.approve_schedule_plan(1001, "sound", "2027-01", slots, chat_id=None, message_id=None)
        plan = r.get_schedule_plan("sound", "2027-01")
        self.assertEqual(schedule_plan.plan_summary(r, plan, None, draft=False).together_notes, [])
        r.set_replacement("sound", "2027-01-03", two, "B", "Replacement", 777, "", "admin", 1001)
        self.assertTrue(schedule_plan.plan_summary(r, plan, None, draft=False).together_notes)

    def test_working_pair_dates_follow_changed_task_day_but_publication_is_frozen(self):
        from bot import schedule_plan
        r = self.registry
        one, two = (t["name"] for t in r.list_service_tasks("sound")[:2])
        for task in (one, two):
            r.set_service_task_enabled(1001, "sound", task, True)
            r.set_service_task_day(1001, "sound", task, 0)
        r.set_service_member_tasks(1001, "sound", "B", [two])
        r.set_member_together(1001, "sound", "A", "sound", "B")
        keys = {p["name"]: p["key"] for p in r.readiness_people("sound")}
        slots = {"2027-01-03": {one: [keys["A"]], two: [keys["B"]]}}
        catalog = [{"name": t, "needed": 1, "max": 1, "day": 0} for t in (one, two)]
        r.save_schedule_draft("sound", "2027-01", run_id=None, dates=list(slots),
                              tasks=catalog, slots=slots, last_served={})
        r.approve_schedule_plan(1001, "sound", "2027-01", slots, chat_id=None, message_id=None,
                                approved_slot_days={"2027-01-03": {one: {keys["A"]: 0}, two: {keys["B"]: 0}}})
        r.set_service_task_day(1001, "sound", two, 1)
        plan = r.get_schedule_plan("sound", "2027-01")
        self.assertTrue(schedule_plan.plan_summary(r, plan, None, draft=True).together_notes)
        self.assertEqual(schedule_plan.plan_summary(r, plan, None, draft=False).together_notes, [])

    def test_closing_summary_contains_incompatible_pair_notice(self):
        import asyncio
        import logging
        from zoneinfo import ZoneInfo
        from bot import readiness
        from tests.test_readiness import fake_bot
        r = self.registry
        r.set_member_together(1001, "sound", "A", "kitchen", "C")
        runs = self.make_runs()
        r.record_readiness_answer("poll-sound", 111, "", "", ["2027-01-03"])
        r.record_readiness_answer("poll-kitchen", 333, "", "", ["2027-01-10"])
        r.close_readiness_run(runs["sound"]["id"])
        run = r.get_readiness_run_by_id(runs["sound"]["id"])
        bot = fake_bot()
        asyncio.run(readiness.finish_run(bot, r, run, r.get_service("sound"),
                                         ZoneInfo("Europe/Moscow"), 1001,
                                         logging.getLogger("test-together"), 700))
        texts = [str(call.args[1] if len(call.args) > 1 else call.kwargs.get("text", ""))
                 for call in bot.send_message.await_args_list]
        self.assertTrue(any("Совместное назначение не подтверждено" in text for text in texts), texts)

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

    def test_pair_can_keep_primary_bundle_but_not_ordinary_double_assignment(self):
        from bot.schedule_planner import PlanInput, Plan
        from bot.member_together import coordinate
        day = date(2027, 1, 3)
        for bundled in (True, False):
            with self.subTest(bundled=bundled):
                data = PlanInput(dates=(day,), needed={"One": 1, "Two": 1, "Three": 1},
                                 tasks={"A": frozenset({"One", "Two"}), "B": frozenset({"Three"}),
                                        "C": frozenset({"Two"})},
                                 free={p: frozenset({day}) for p in "ABC"},
                                 bundles={"A": frozenset({"One", "Two"})} if bundled else {})
                baseline = Plan({(day, "One"): ["A"], (day, "Two"): ["A" if bundled else "C"],
                                 (day, "Three"): ["B"]}, data.needed)
                result, failures = coordinate({"S": baseline}, {"S": data}, [(("S", "A"), ("S", "B"))])
                self.assertEqual(failures, [])
                self.assertEqual(result["S"].covered_required(), 3)
                self.assertEqual(result["S"].slots[(day, "Two")], ["A" if bundled else "C"])

    def test_pair_can_split_conflicting_baseline_bundle_without_losing_coverage(self):
        from bot.schedule_planner import PlanInput, Plan
        from bot.member_together import coordinate
        day = date(2027, 1, 3)
        data = PlanInput(dates=(day,), needed={"One": 1, "Two": 1},
                         tasks={"A": frozenset({"One", "Two"}), "B": frozenset({"Two"})},
                         free={p: frozenset({day}) for p in "AB"},
                         bundles={"A": frozenset({"One", "Two"})})
        baseline = Plan({(day, "One"): ["A"], (day, "Two"): ["A"]}, data.needed)
        result, failures = coordinate({"S": baseline}, {"S": data}, [(("S", "A"), ("S", "B"))])
        self.assertEqual(failures, [])
        self.assertEqual(result["S"].slots, {(day, "One"): ["A"], (day, "Two"): ["B"]})
        self.assertEqual(result["S"].covered_required(), 2)

    def test_pair_displaces_duty_holder_to_another_full_primary_role(self):
        from bot.schedule_planner import PlanInput, Plan
        from bot.member_together import coordinate, _valid
        day = date(2027, 1, 3)
        data = PlanInput(dates=(day,), needed={"Team": 1, "Lead": 1, "Duty": 1},
                         extra={"Team": 1}, dependencies={"Duty": ("Team", "Lead")},
                         tasks={"A": frozenset({"Team"}), "B": frozenset({"Team"}),
                                "D": frozenset({"Team", "Lead", "Duty"}), "E": frozenset({"Lead"})},
                         free={p: frozenset({day}) for p in "ABDE"})
        baseline = Plan({(day, "Team"): ["D"], (day, "Lead"): ["E"], (day, "Duty"): ["D"]}, data.needed)
        result, failures = coordinate({"S": baseline}, {"S": data}, [(("S", "A"), ("S", "B"))])
        self.assertEqual(failures, [])
        self.assertEqual(set(result["S"].slots[(day, "Team")]), {"A", "B"})
        self.assertEqual(result["S"].slots[(day, "Lead")], ["D"])
        self.assertEqual(result["S"].slots[(day, "Duty")], ["D"])
        self.assertTrue(_valid(result["S"], data))

    def test_pair_repair_keeps_only_preferred_duty_holder_free_for_duty(self):
        from dataclasses import replace
        from bot.member_together import _reserved_plan, _valid, coordinate
        from bot.schedule_planner import Plan

        data = self.data(
            {"T": [0, 1], "D": [0, 1], "P": [0, 1], "X": [0], "Y": [1]},
            needed={"Team": 1, "Other": 1, "Duty": 1},
            tasks={"T": ["Team"], "D": ["Duty", "Other"], "P": ["Other"],
                   "X": ["Other"], "Y": ["Other"]},
        )
        data = replace(data, dependencies={"Duty": ("Team",)}, dependency_modes={"Duty": "preferred"})
        first, second = data.dates
        baseline = Plan({
            (first, "Team"): ["T"], (first, "Other"): ["X"], (first, "Duty"): ["D"],
            (second, "Team"): ["T"], (second, "Other"): ["P"], (second, "Duty"): ["D"],
        }, data.needed)
        unchanged = _reserved_plan(data, baseline, {})
        self.assertEqual(unchanged.slots, baseline.slots)
        reserved = _reserved_plan(data, baseline, {"P": [(first, "Other")]})
        self.assertIsNotNone(reserved)
        self.assertEqual(reserved.covered_required(), 6)
        self.assertTrue(_valid(reserved, data))
        self.assertEqual(reserved.slots, {
            **baseline.slots, (first, "Other"): ["P"], (second, "Other"): ["Y"],
        })

        peer = self.data({"A": [0], "B": [1]})
        plans, failures = coordinate(
            {"S": baseline, "Peer": Plan({(first, "Task"): ["A"], (second, "Task"): ["B"]}, peer.needed)},
            {"S": data, "Peer": peer}, [(("S", "P"), ("Peer", "A"))],
        )
        self.assertFalse(failures)
        self.assertEqual(plans["S"].slots, reserved.slots)
        self.assertEqual(baseline.slots[second, "Other"], ["P"])
        unavailable = replace(data, free={**data.free, "Y": frozenset()})
        self.assertIsNone(_reserved_plan(unavailable, baseline, {"P": [(first, "Other")]}))

    def test_frozen_peer_dates_override_changed_live_personal_day(self):
        from bot.schedule_planner import Plan
        from bot.member_together import coordinate, assigned_days
        day = date(2027, 1, 3)
        own = self.data({"A": [0], "B": [1]})
        peer = self.data({"C": [0, 1]}, offsets={(day, "Task", "C"): date(2027, 1, 4)})
        frozen = Plan({(day, "Task"): ["C"]}, peer.needed)
        from bot.schedule_planner import build_plan
        result, failures = coordinate({"S": build_plan(own), "T": build_plan(peer)},
                                     {"S": own, "T": peer}, [(("S", "A"), ("T", "C"))], frozen={"T": frozen})
        self.assertEqual(failures, [])
        self.assertEqual(assigned_days(result["S"], "A"), {day})

    def test_optional_duty_anchors_survive_same_and_cross_service_pair_coordination(self):
        from bot.schedule_planner import Plan, PlanInput, build_plan
        from bot.member_together import coordinate, assigned_days, _valid
        first, second = days = (date(2027, 1, 3), date(2027, 1, 10))
        tasks = {"A": {"Team"}, "F": {"Team"}, "C": {"Team", "Duty"},
                 "D": {"Team", "Duty"}, "B": {"Lead"}, "E": {"Lead"}}
        data = PlanInput(
            dates=days, needed={"Team": 1, "Lead": 1, "Duty": 1}, extra={"Team": 1},
            dependencies={"Duty": ("Team", "Lead")},
            tasks={p: frozenset(t) for p, t in tasks.items()},
            free={p: frozenset(days) for p in tasks},
        )
        baseline = Plan({
            (first, "Team"): ["A", "C"], (first, "Lead"): ["E"], (first, "Duty"): ["C"],
            (second, "Team"): ["F", "D"], (second, "Lead"): ["B"], (second, "Duty"): ["D"],
        }, data.needed)
        for cross_service in (False, True):
            with self.subTest(cross_service=cross_service):
                inputs, plans = {"S": data}, {"S": baseline}
                peer = ("S", "B")
                if cross_service:
                    other = PlanInput(dates=days, needed={"Role": 1},
                                      tasks={"P": frozenset({"Role"})}, free={"P": frozenset(days)})
                    inputs["Other"], plans["Other"] = other, build_plan(other)
                    peer = ("Other", "P")
                result, failures = coordinate(plans, inputs, [(("S", "A"), peer)])
                self.assertEqual(failures, [])
                self.assertTrue(assigned_days(result["S"], "A"))
                self.assertEqual(assigned_days(result["S"], "A"), assigned_days(result[peer[0]], peer[1]))
                self.assertEqual(result["S"].covered_required(), 6)
                self.assertTrue(_valid(result["S"], data))
                for day in days:
                    self.assertTrue(result["S"].slots[(day, "Duty")])
                    self.assertTrue(set(result["S"].slots[(day, "Duty")]) <= set(
                        result["S"].slots[(day, "Team")] + result["S"].slots[(day, "Lead")],
                    ))
                self.assertEqual(baseline.slots[(first, "Duty")], ["C"])

    def test_all_pairs_can_revise_shared_day_choice(self):
        from dataclasses import replace
        from bot.schedule_planner import Plan
        from bot.member_together import coordinate, assigned_days
        data = self.data({"A": [0, 1], "B": [0, 1], "C": [0], "D": [0], "X": [1], "Y": [1]},
                         needed={"Task": 2})
        first, second = data.dates
        baseline = Plan({(first, "Task"): ["C", "D"], (second, "Task"): ["X", "Y"]}, data.needed)
        pairs = [(("S", "A"), ("S", "B")), (("S", "C"), ("S", "D"))]
        result, failures = coordinate({"S": baseline}, {"S": data}, pairs,
                                      preferred_days={("S", "B"): frozenset({first})})
        self.assertEqual(failures, [])
        self.assertEqual(assigned_days(result["S"], "A"), frozenset({second}))
        self.assertEqual(assigned_days(result["S"], "B"), frozenset({second}))
        self.assertEqual(assigned_days(result["S"], "C"), frozenset({first}))
        self.assertEqual(assigned_days(result["S"], "D"), frozenset({first}))

    def test_search_revisits_earlier_pair_after_later_conflict(self):
        from bot.schedule_planner import Plan, PlanInput
        from bot.member_together import coordinate, assigned_days
        first, second, third = dates = tuple(date(2027, 1, n) for n in (3, 10, 17))
        free = {"A": {first, second}, "B": {first, second},
                "C": {second, third}, "D": {second, third},
                "E": {first, third}, "F": {first, third},
                "X": {second}, "Y": {second}}
        data = PlanInput(dates=dates, needed={"Task": 2},
                         free={p: frozenset(values) for p, values in free.items()},
                         tasks={p: frozenset({"Task"}) for p in free})
        baseline = Plan({(first, "Task"): ["A", "B"], (second, "Task"): ["X", "Y"],
                         (third, "Task"): ["C", "D"]}, data.needed)
        pairs = [(("S", "A"), ("S", "B")), (("S", "C"), ("S", "D")),
                 (("S", "E"), ("S", "F"))]
        preferred = {("S", "B"): frozenset({first}), ("S", "D"): frozenset({third}),
                     ("S", "F"): frozenset({first})}
        result, failures = coordinate({"S": baseline}, {"S": data}, pairs, preferred_days=preferred)
        self.assertEqual(failures, [])
        self.assertEqual(assigned_days(result["S"], "A"), frozenset({first}))
        self.assertEqual(assigned_days(result["S"], "C"), frozenset({second}))
        self.assertEqual(assigned_days(result["S"], "E"), frozenset({third}))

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

    def test_optional_pair_reservations_cannot_exceed_personal_monthly_limits(self):
        from dataclasses import replace
        from bot.schedule_planner import build_plan
        data = replace(self.data({"A": [0, 1], "B": [0, 1]}),
                       extra={"Task": 1}, limits={"A": (0, 1), "B": (0, 1)},
                       personal_limits=frozenset({"A", "B"}))
        baseline = build_plan(data)
        result, failures = self.solve({"S": data}, (("S", "A"), ("S", "B")))
        self.assertEqual(len(failures), 1)
        self.assertEqual(result["S"].covered_required(), baseline.covered_required())
        self.assertTrue(all(load <= 1 for load in result["S"].load().values()))

    def test_pair_keeps_unavoidable_required_overload(self):
        from dataclasses import replace
        data = replace(self.data({"A": [0, 1], "B": [0, 1]}, needed={"Task": 2}),
                       limits={"A": (0, 1), "B": (0, 1)})
        result, failures = self.solve({"S": data}, (("S", "A"), ("S", "B")))
        self.assertEqual(failures, [])
        self.assertEqual(result["S"].covered_required(), 4)
        self.assertEqual(result["S"].load(), {"A": 2, "B": 2})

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

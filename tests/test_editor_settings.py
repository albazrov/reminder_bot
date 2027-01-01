import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from bot import identity_catalog, identity_sync, readiness
from bot.schedule_editor import EditorConflict, execute
from bot.service_registry import READINESS_PHRASES, ServiceRegistry

ADMIN = 1001
MONTH = "2027-02"
VIEW = {"format": "png", "show_changes": False, "update": "new", "switch": "add"}


class EditorSettingsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.registry = ServiceRegistry(Path(tmp.name) / "registry.sqlite3")
        self.registry.initialize(ADMIN, -10001)
        self.registry.set_group_chat(ADMIN, "sound", -10002, enabled=True)
        self.registry.bind_service_member(ADMIN, "sound", "Анна", 91827364, tasks=["звук"])
        self.version = self.call("load")["version"]
        self.registry.on_change = Mock()

    def call(self, action, actor=ADMIN, service="sound", **payload):
        if action != "load":
            payload.setdefault("version", self.version)
        return execute(self.registry, actor, service, MONTH, {"action": action, **payload})

    def test_settings_and_previews_without_plan_are_read_only_and_private(self):
        before = self.call("settings")
        self.assertEqual(set(before), {"version", "view", "texts", "poll", "has_chat", "running", "window_options"})
        self.assertTrue(before["has_chat"])
        self.assertFalse(before["running"])
        self.assertNotIn("91827364", json.dumps(before))
        self.assertEqual(before["view"], {"format": "text", "show_changes": True, "update": "edit", "switch": "replace"})
        kinds = {item["kind"]: item for item in before["texts"]}
        self.assertEqual(set(kinds), {"intro", "rem", "q", "done", "chat", "pub", "pubupd"}
                         | {"ph." + name for name in READINESS_PHRASES})
        self.assertEqual(kinds["q"]["limit"], 300)
        self.assertIn("people", kinds["intro"]["fields"])
        self.assertIsNone(kinds["pub"]["value"])
        self.assertNotIn("-10002", json.dumps(before))
        for kind in kinds:
            with self.subTest(kind=kind):
                response = self.call("text_preview", kind=kind, value=None)
                self.assertEqual(response["version"], self.version)
                self.assertTrue(response["preview"])
                self.assertNotIn("91827364", response["preview"])
                self.assertNotIn("\x00", response["preview"])
        self.assertIn("картинка", self.call("view_preview", view=VIEW)["preview"])
        self.assertEqual(self.call("settings"), before)
        self.assertIsNone(self.registry.get_schedule_plan("sound", MONTH))
        self.registry.on_change.assert_not_called()

    def poll_form(self):
        poll = self.call("settings")["poll"]
        self.assertEqual([p["name"] for p in poll["people"]], ["Анна"])
        for person in poll["people"]:
            del person["name"]
        return poll

    def test_poll_save_keeps_existing_run_votes_and_custom_texts(self):
        self.registry.set_readiness_settings(ADMIN, "sound", intro_template="Команда {month}", people_needed=3)
        run = self.registry.create_readiness_run("sound", MONTH, status="open", dates=["2027-02-07"],
                                                 deadline="2027-01-29T20:00:00+03:00", poll_id="poll")
        self.registry.record_readiness_answer("poll", 91827364, "", "Анна", ["2027-02-07"])
        votes = self.registry.list_readiness_answers(run["id"])
        self.version = self.call("load")["version"]
        self.assertTrue(self.call("settings")["running"])
        poll = self.poll_form()
        poll.update(enabled=True, duration_days=6, remind_days=4, start_time="09:00", deadline_time="23:00",
                    reverse_poll=True, allocation_priority=2, month_min=2, month_max=3)
        for mode in ("plain", "dates", "tasks"):
            poll["format"] = mode
            response = self.call("poll_save", poll=poll)
            self.assertNotEqual(self.version, response["version"])
            self.version = response["version"]
            self.assertEqual(self.version, self.call("load")["version"])
            self.assertEqual(self.poll_form(), poll)
            stored = self.registry.get_readiness_settings("sound")
            self.assertEqual(readiness.poll_format(stored), mode)
            self.assertIsNotNone(stored["enabled_at"])
            self.assertEqual(stored["intro_template"], "Команда {month}")
            self.assertEqual(stored["people_needed"], 3)
            self.assertEqual(self.registry.get_readiness_run("sound", MONTH), run)
            self.assertEqual(self.registry.list_readiness_answers(run["id"]), votes)

    @patch("bot.service_registry._current_month", return_value=MONTH)
    def test_poll_personal_day_and_window_return_fresh_approved_version(self, _month):
        slots = {"2027-02-07": {"звук": ["Анна"]}}
        self.registry.save_schedule_draft("sound", MONTH, run_id=None, dates=list(slots),
                                          tasks=[{"name": "звук", "needed": 1}], slots=slots, last_served={})
        self.registry.approve_schedule_plan(ADMIN, "sound", MONTH, slots, chat_id=-10002,
                                             message_id=15, message_ids=[15])
        with self.registry._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            identity_catalog.create_catalog(db)
            identity_catalog.backfill_catalog(db)
            identity_sync.prepare(db)
        self.version = self.call("load")["version"]
        poll = self.poll_form()
        poll.update(day_from=-1, day_to=1)
        poll["people"][0]["day"] = -3
        self.registry.on_change.reset_mock()
        response = self.call("poll_save", poll=poll)
        self.registry.on_change.assert_called_once_with()
        self.assertEqual(self.call("load")["version"], response["version"])
        self.assertNotEqual(response["version"], self.version)
        with self.assertRaises(EditorConflict):
            self.call("poll_save", poll=poll)
        self.version = response["version"]
        self.assertEqual(self.poll_form(), poll)
        stored = self.registry.get_schedule_plan("sound", MONTH)
        self.assertEqual(stored["approved"], slots)
        self.assertEqual(stored["tasks"][0]["window"], [-1, 1])
        self.assertTrue(stored["republish"])
        with self.registry._connection() as db:
            self.assertEqual(db.execute("SELECT day_offset FROM memberships WHERE membership_id=?",
                                        (poll["people"][0]["key"],)).fetchone()[0], -3)
        poll["people"][0]["day"] = None
        self.call("poll_save", poll=poll)
        self.assertIsNone(self.registry.list_service_members("sound")[0]["day_offset"])

    def test_poll_rejects_bad_fields_invalid_members_and_rolls_back_late_failure(self):
        poll = self.poll_form()
        person = poll["people"][0]
        for extra in ({"enabled": 1}, {"format": []}, {"duration_days": 0}, {"remind_days": 3},
                      {"start_time": "25:00"}, {"deadline_time": "1９:00"},
                      {"day_from": 1}, {"month_min": 3, "month_max": 2},
                      {"allocation_priority": True}, {"intro_template": "Лишнее"}, {"people": []},
                      {"people": [person, person]}, {"people": [{"key": "other", "day": 0}]},
                      {"people": [{**person, "name": "Подмена"}]}, {"people": [{**person, "day": False}]},
                      {"people": [{**person, "day": -7}]}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.call("poll_save", poll={**poll, "reverse_poll": True, **extra})
        with self.registry._connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM readiness_settings WHERE service_id='sound'").fetchone())
        self.assertEqual(self.version, self.call("load")["version"])
        self.registry.on_change.assert_not_called()

    def test_poll_cannot_set_the_day_of_an_unlinked_namesake_after_rejoin(self):
        from bot.excel_parser import RosterMember
        from bot.identity_rehearsal import prepare_test_catalog
        prepare_test_catalog(self.registry)
        roster = [RosterMember("Олег", ("звук",))]
        self.registry.sync_service_rosters({"sound": roster})
        self.version = self.call("load")["version"]
        poll = self.call("settings")["poll"]
        old = next(p["key"] for p in poll["people"] if p["name"] == "Олег")
        for person in poll["people"]:
            if person.pop("name") == "Олег":
                person["day"] = 2
        self.registry.sync_service_rosters({"sound": []})
        self.registry.sync_service_rosters({"sound": roster})
        with self.assertRaises(EditorConflict):
            self.call("poll_save", poll=poll)
        self.version = self.call("load")["version"]
        with self.assertRaisesRegex(ValueError, "личные дни"):
            self.call("poll_save", poll=poll)
        with self.registry._connection() as db:
            member, day = db.execute(
                "SELECT membership_id, day_offset FROM service_members WHERE service_id='sound' AND name='Олег'"
            ).fetchone()
        self.assertNotEqual(str(member), old)
        self.assertIsNone(day)

    def test_batch_of_days_rolls_back_and_cannot_overwrite_a_team_edit(self):
        self.registry.bind_service_member(ADMIN, "sound", "Олег", 41827361, tasks=["звук"])
        self.version = self.call("load")["version"]
        poll = self.call("settings")["poll"]
        self.assertEqual(len(poll["people"]), 2)
        first, second = poll["people"]
        poll.update(enabled=True, people=[{"key": first["key"], "day": 0}, {"key": second["key"], "day": 7}])
        self.registry.on_change.reset_mock()
        with self.assertRaises(ValueError):
            self.call("poll_save", poll=poll)
        self.registry.on_change.assert_not_called()
        self.assertEqual([p["day_offset"] for p in self.registry.list_service_members("sound")], [None, None])
        self.assertFalse(self.registry.get_readiness_settings("sound")["enabled"])
        self.registry.set_service_member_day(ADMIN, "sound", second["name"], 4)
        poll["people"][1]["day"] = -2
        with self.assertRaises(EditorConflict):
            self.call("poll_save", poll=poll)
        self.assertEqual([p["day_offset"] for p in self.registry.list_service_members("sound")], [None, 4])

    def test_tasks_and_dependencies_share_snapshot_and_preserve_outer_transaction(self):
        from bot import registry_relations

        original = registry_relations.dependencies
        def read(db, *args):
            self.assertTrue(db.in_transaction)
            return original(db, *args)

        with patch.object(registry_relations, "dependencies", side_effect=read):
            self.registry.list_service_tasks("sound")
            with self.registry._connection() as db:
                self.registry.list_service_tasks("sound", connection=db)
                self.assertFalse(db.in_transaction)
                db.execute("BEGIN IMMEDIATE")
                self.registry.list_service_tasks("sound", connection=db)
                self.assertTrue(db.in_transaction)

    def test_account_and_unlinked_row_with_same_number_have_separate_days(self):
        with self.registry._connection() as db:
            row = db.execute("INSERT INTO service_members(service_id,name,source,updated_at) "
                             "VALUES ('sound','Ира','manual',CURRENT_TIMESTAMP)").lastrowid
            db.execute("UPDATE service_members SET telegram_id=? WHERE name='Анна'", (row,))
        self.version = self.call("load")["version"]
        self.assertEqual(len({p["key"] for p in self.call("settings")["poll"]["people"]}), 2)

    def test_legacy_aliases_have_one_shared_personal_day(self):
        with self.registry._connection() as db:
            db.execute("INSERT INTO service_members(service_id,name,telegram_id,source,day_offset,updated_at) "
                       "VALUES ('sound','Аня',91827364,'manual',-3,CURRENT_TIMESTAMP)")
        self.version = self.call("load")["version"]
        poll = self.poll_form()
        self.assertEqual(poll["people"][0]["day"], -3)
        poll["people"][0]["day"] = 2
        result = self.call("poll_save", poll=poll)
        self.assertEqual(self.call("load")["version"], result["version"])
        self.assertEqual([p["day_offset"] for p in self.registry.list_service_members("sound")], [2, 2])

    def test_publication_uses_selected_month_and_poll_uses_upcoming_month(self):
        self.registry.timezone = ZoneInfo("Asia/Yekaterinburg")
        with patch("bot.editor_settings.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 1, tzinfo=self.registry.timezone)
            preview = self.call("text_preview", kind="intro", value="{month} · {people} · {deadline}")
            clock.now.assert_called_with(self.registry.timezone)
            self.assertIn("январь 2027 · Анна", preview["preview"])
            self.assertIn("февраль 2027", self.call("text_preview", kind="pubupd", value="{month}")["preview"])
        self.registry.on_change.assert_not_called()

    def test_save_view_is_atomic_and_returns_the_next_editor_version(self):
        with patch.object(self.registry, "set_schedule_publication_policy", side_effect=ValueError("откат")):
            with self.assertRaisesRegex(ValueError, "откат"):
                self.call("view_save", view=VIEW)
        self.assertEqual(self.call("load")["version"], self.version)
        self.registry.on_change.assert_not_called()
        result = self.call("view_save", view=VIEW)
        self.assertEqual(result["view"], VIEW)
        self.assertEqual(result["version"], self.call("load")["version"])
        self.assertNotEqual(result["version"], self.version)
        self.registry.on_change.assert_called_once_with()
        with self.registry._connection() as db:
            actions = db.execute(
                "SELECT action FROM configuration_audit WHERE action LIKE 'schedule_publication_%' "
                "AND actor_id=? AND service_id='sound'", (ADMIN,),
            ).fetchall()
        self.assertCountEqual([row[0] for row in actions], ["schedule_publication_" + key for key in VIEW])
        with self.assertRaises(EditorConflict):
            self.call("view_save", view={**VIEW, "format": "text"})

    def test_max_only_example_heading_matches_delivery_and_png_caption(self):
        from bot import editor_settings
        service = {"id": "sound", "name": "Звук", "max_chat_id": -42}
        slots = {"2027-02-07": {"звук": ["Анна"]}}
        self.registry.save_schedule_draft("sound", MONTH, run_id=None, dates=list(slots),
                                          tasks=[{"name":"звук","needed":1}], slots=slots, last_served={})
        self.registry.approve_schedule_plan(ADMIN, "sound", MONTH, slots, chat_id=None, message_id=None)
        stored = self.registry.get_schedule_plan("sound", MONTH)
        settings = self.registry.get_readiness_settings("sound")
        people = self.registry.readiness_people("sound")
        for sent in (False, True):
            with patch.object(self.registry, "max_schedule_publication", return_value={"queued": sent}):
                def example(fmt):
                    return editor_settings._example(self.registry, service, MONTH, stored, settings, people,
                                                    {**VIEW, "format":fmt, "show_changes":True})
                caption = example("png")["caption"]
                self.assertEqual("обновл" in caption.lower(), sent)
                self.assertTrue(example("text")["sample"].startswith(caption))

    def test_view_preview_uses_the_proposed_policy_without_changing_the_publication(self):
        slots = {"2027-02-07": {"звук": ["Анна"]}}
        self.registry.save_schedule_draft("sound", MONTH, run_id=None, dates=list(slots),
                                          tasks=[{"name": "звук", "needed": 1}], slots=slots, last_served={})
        self.registry.approve_schedule_plan(ADMIN, "sound", MONTH, slots, chat_id=-10002,
                                             message_id=15, message_ids=[15])
        before = self.registry.get_schedule_plan("sound", MONTH)
        self.version = self.call("load")["version"]
        self.registry.on_change.reset_mock()
        preview = self.call("view_preview", view=VIEW)
        self.assertIn("Прежний формат останется", preview["preview"])
        self.assertTrue(preview["png"].startswith("iVBOR"))
        text = self.call("view_preview", view={**VIEW, "format": "text"})
        self.assertIn("Анна", text["sample"])
        self.assertEqual(self.registry.get_schedule_plan("sound", MONTH), before)
        self.assertEqual(self.call("load")["version"], self.version)
        self.registry.on_change.assert_not_called()

    def test_save_and_reset_do_not_overwrite_other_texts_or_the_draft(self):
        self.registry.set_readiness_phrase(ADMIN, "sound", "changes", "Поправки")
        self.registry.save_schedule_draft("sound", MONTH, run_id=None, dates=["2027-02-07"],
                                          tasks=[{"name": "звук", "needed": 1}],
                                          slots={"2027-02-07": {"звук": ["Анна"]}}, last_served={})
        original = self.registry.get_schedule_plan("sound", MONTH)
        self.version = self.call("load")["version"]
        for kind, value in (("ph.empty", "Свободно"), ("pub", "График {month}"), ("ph.empty", None), ("pub", None)):
            saved = self.call("text_save", kind=kind, value=value)
            items = {item["kind"]: item for item in saved["texts"]}
            self.assertEqual(items[kind]["value"], value)
            self.assertEqual(items["ph.changes"]["value"], "Поправки")
            self.assertNotEqual(self.version, saved["version"])
            self.version = saved["version"]
            self.assertEqual(self.call("load")["version"], self.version)
        self.assertEqual(self.registry.get_schedule_plan("sound", MONTH), original)

    def test_bad_values_and_unrelated_settings_are_rejected_before_save(self):
        for action in ("text_preview", "text_save"):
            for kind, value in (("enabled", True), ("enabled", "true"), ("ph.unknown", "нет"), ([], None),
                                ("q", "X" * 301), ("pub", "{people}"), ("rem", ""), ("chat", "\x00"),
                                ("ph.empty", "А\nБ"), ("ph.free_days", "{month}"), ("done", "\ud800")):
                with self.subTest(action=action, kind=kind), self.assertRaises(ValueError):
                    self.call(action, kind=kind, value=value)
            with self.assertRaises(ValueError):
                self.call(action, kind="intro")
        for action in ("view_preview", "view_save"):
            for extra in ({"format": "jpg"}, {"switch": "remove"}, {"update": "post"},
                          {"show_changes": 1}, {"group_chat_id": -123}):
                with self.subTest(action=action, extra=extra), self.assertRaises(ValueError):
                    self.call(action, view={**VIEW, **extra})
        with self.assertRaises(ValueError):
            self.call("text_save", kind="pub", value=None, operations=[{"op": "remove"}])
        self.assertEqual(self.call("load")["version"], self.version)
        self.registry.on_change.assert_not_called()

    def test_permissions_are_rechecked_and_telegram_changes_invalidate_open_forms(self):
        self.registry.add_service_admin(ADMIN, "sound", 2002)
        self.assertEqual(self.call("settings", 2002)["version"], self.version)
        self.registry.remove_service_admin(ADMIN, "sound", 2002)
        for action in ("settings", "view_save", "text_preview", "text_save", "view_preview", "poll_save"):
            with self.assertRaises(PermissionError):
                self.call(action, 2002)
        self.registry.set_schedule_publication_format(ADMIN, "sound", "png")
        with self.assertRaises(EditorConflict):
            self.call("text_save", kind="pub", value="Устарело")
        self.version = self.call("load")["version"]
        self.registry.set_readiness_settings(ADMIN, "sound", reverse_poll=True)
        with self.assertRaises(EditorConflict):
            self.call("view_save", view=VIEW)
        self.version = self.call("load")["version"]
        texts = {item["kind"]: item for item in self.call("settings")["texts"]}
        self.assertEqual(texts["q"]["default"], readiness.DEFAULT_READINESS_QUESTION_REVERSE)
        self.registry.set_service_enabled(ADMIN, "sound", False)
        with self.assertRaises(PermissionError):
            self.call("text_save", kind="intro", value="Текст")

    def test_concurrent_forms_do_not_overwrite_each_other(self):
        def save(value):
            try:
                self.call("text_save", kind="intro", value=value)
                return True
            except EditorConflict:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(save, ("Первая", "Вторая")), (True, False))
        self.registry.on_change.assert_called_once_with()

import json
import sqlite3
import unittest

from bot.identity_catalog import backfill_catalog
from bot.team_changes import editable_card, save_card, StaleCard
from tests.test_team_directory import TeamFixture


class TeamChangesTest(TeamFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.db.commit()
        self.events = []
        self.registry.on_change = lambda: self.events.append(True)
        self.initial = self.read()

    def read(self, actor=1001):
        with self.db:
            self.db.execute("BEGIN")
            card = editable_card(self.registry, self.db, actor, "kitchen", self.key, "2027-01")
            return {section["service_id"]: section for section in card["memberships"]}

    def change(self, service, **fields):
        section = self.initial[service]
        return {"membership_id": section["membership_id"], "revision": section["revision"], "fields": fields}

    def save(self, *changes, actor=1001):
        return save_card(self.registry, actor, "kitchen", self.key, "2027-01", list(changes))

    def test_batch_commits_once_with_correlated_audit(self):
        batch = self.save(self.change("kitchen", day_offset=-3, short_name="Аня"),
                          self.change("sound", limit=[1, 3]))
        self.assertEqual(self.events, [True])
        saved = self.read()
        self.assertEqual(saved["kitchen"]["day_offset"], -3)
        self.assertEqual(saved["kitchen"]["short_name"], "Аня")
        self.assertIsNone(saved["sound"]["day_offset"])
        self.assertEqual(saved["sound"]["month_max"], 3)
        rows = self.db.execute(
            "SELECT actor_id,service_id,details_json FROM configuration_audit WHERE action='team_card_saved'"
        ).fetchall()
        self.assertEqual({row[1] for row in rows}, {"kitchen", "sound"})
        for actor, service, details in rows:
            self.assertEqual(actor, 1001)
            item = json.loads(details)
            self.assertEqual(item["batch"], batch)
            self.assertEqual(item["membership_id"], saved[service]["membership_id"])
            self.assertNotEqual(item["before"], item["after"])

    def test_second_failure_reverts_data_audit_and_notification(self):
        before = list(self.db.iterdump())
        with self.assertRaises(ValueError):
            self.save(self.change("kitchen", day_offset=4), self.change("sound", limit=[4, 2]))
        self.assertEqual(before, list(self.db.iterdump()))
        self.assertFalse(self.events)

    def test_denies_foreign_service_and_other_person(self):
        with self.assertRaises(PermissionError):
            self.save(self.change("kitchen", limit=[0, 3]), self.change("sound", day_offset=0), actor=2001)
        other = self.change("sound", day_offset=1)
        other["membership_id"] = self.db.execute(
            "SELECT membership_id FROM memberships WHERE service_id='sound' AND local_name='Анна'"
        ).fetchone()[0]
        with self.assertRaises(PermissionError):
            self.save(other)
        self.assertEqual(self.initial, self.read())

    def test_stale_data_and_access_revocation(self):
        change = self.change("kitchen", limit=[0, 2])
        self.registry.set_service_member_day(1001, "kitchen", "Анна", 2)
        with self.assertRaises(StaleCard):
            self.save(change)
        self.db.execute("DELETE FROM service_admins WHERE telegram_id=2001")
        self.db.commit()
        with self.assertRaises(PermissionError):
            self.save(change, actor=2001)

    def test_task_scope_disabled_tasks_and_replay(self):
        foreign = self.initial["sound"]["tasks"][0]["issue_id"]
        with self.assertRaises(ValueError):
            self.save(self.change("kitchen", issue_ids=[foreign]))
        task = self.initial["kitchen"]["tasks"][0]["issue_id"]
        change = self.change("kitchen", issue_ids=[task])
        self.save(change, actor=2001)
        self.assertEqual(set(self.registry.list_service_members("kitchen")[0]["tasks"]), {"A", "B"})
        with self.assertRaises(StaleCard):
            self.save(change)

    def test_exclusion_requires_peer_access_and_leaves_other_service(self):
        for s, name, peer, other in [("kitchen", "Анна", "sound", "Анна"), ("sound", "Анна", "kitchen", "Анна")]:
            self.db.execute("INSERT INTO member_together VALUES (?,?,?,?,1001,CURRENT_TIMESTAMP)",
                            (s, name, peer, other))
        self.db.commit()
        self.initial = self.read(actor=2001)
        self.assertFalse(self.initial["kitchen"]["can_exclude"])
        with self.assertRaises(PermissionError):
            self.save(self.change("kitchen", exclude=True), actor=2001)
        self.initial = self.read()
        self.assertTrue(self.initial["kitchen"]["can_exclude"])
        self.save(self.change("kitchen", exclude=True))
        self.assertFalse(self.registry.list_service_members("kitchen"))
        self.assertEqual(len(self.registry.list_service_members("sound")), 2)
        self.assertFalse(self.db.execute("SELECT * FROM member_together").fetchall())
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    def test_conflicting_draft_owner_rejects_exclusion_and_task_removal(self):
        day = "2027-01-03"
        slots = json.dumps({day: {"A": ["Анна"]}})
        owners = json.dumps([{"sunday": day, "task": "A", "key": "Анна", "name": "Анна", "telegram_id": 9001}])
        self.db.execute(
            "INSERT INTO schedule_plans(service_id,month,dates_json,tasks_json,slots_json,editor_owners_json,updated_at) "
            "VALUES ('kitchen','2027-01','[]','[]',?,?,CURRENT_TIMESTAMP)", (slots, owners),
        )
        self.db.commit()
        with self.assertRaises(StaleCard):
            self.save(self.change("kitchen", exclude=True))
        self.initial = self.read()
        self.assertFalse(self.initial["kitchen"]["can_exclude"])
        self.assertIsNone(self.initial["kitchen"]["draft_sundays"])
        self.assertFalse(self.initial["kitchen"]["unverified_draft_owner"])
        for fields in ({"exclude": True}, {"issue_ids": []}):
            with self.assertRaises(StaleCard):
                self.save(self.change("kitchen", **fields))
        from bot import identity_sync
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            identity_sync.prepare(self.db)
        with self.assertRaises(StaleCard):
            self.registry.remove_service_member(1001, "kitchen", "Анна")
        self.assertEqual(self.db.execute("SELECT slots_json FROM schedule_plans").fetchone()[0], slots)
        self.assertFalse(self.events)

    def test_exclusion_preview_lists_affected_draft_weeks_across_months(self):
        with self.db:
            for month, slots in (
                ("2027-02", {"2027-02-07": {"A": ["Анна · 3001"]}, "2027-02-14": {"A": ["Другая"]}}),
                ("2026-12", {"2026-12-27": {"A": ["Анна"], "D": ["Анна"]}}),
            ):
                self.db.execute(
                    "INSERT INTO schedule_plans(service_id,month,dates_json,tasks_json,slots_json,updated_at) "
                    "VALUES ('kitchen',?,'[]','[]',?,CURRENT_TIMESTAMP)", (month, json.dumps(slots)),
                )
        self.initial = self.read(actor=2001)
        section = self.initial["kitchen"]
        self.assertEqual(section["dates"], [])
        self.assertEqual(section["draft_sundays"], ["2026-12-27", "2027-02-07"])
        self.save(self.change("kitchen", exclude=True), actor=2001)
        drafts = {month: json.loads(slots) for month, slots in self.db.execute(
            "SELECT month,slots_json FROM schedule_plans WHERE service_id='kitchen'"
        )}
        self.assertEqual(drafts["2026-12"]["2026-12-27"], {"A": [], "D": []})
        self.assertEqual(drafts["2027-02"], {"2027-02-07": {"A": []}, "2027-02-14": {"A": ["Другая"]}})

    def test_exclusion_preserves_approved_plan(self):
        slots = json.dumps({"2027-01-03": {"A": ["Анна"]}})
        self.db.execute(
            "INSERT INTO schedule_plans(service_id,month,dates_json,tasks_json,slots_json,approved_json,updated_at) "
            "VALUES ('kitchen','2027-01','[]','[]',?,?,CURRENT_TIMESTAMP)", (slots, slots),
        )
        self.db.commit()
        self.initial = self.read()
        self.save(self.change("kitchen", exclude=True))
        approved, draft = self.db.execute("SELECT approved_json,slots_json FROM schedule_plans").fetchone()
        self.assertEqual(approved, slots)
        self.assertEqual(json.loads(draft)["2027-01-03"]["A"], [])

    def full_card(self, actor=1001):
        with self.db:
            self.db.execute("BEGIN")
            return editable_card(self.registry, self.db, actor, "kitchen", self.key, "2027-01")

    def allow(self, *services):
        with self.db:
            for sid in services:
                self.db.execute("UPDATE services SET enabled=1 WHERE id=?", (sid,))
                self.db.execute(
                    "INSERT INTO service_admins(service_id,telegram_id,created_by,created_at) "
                    "VALUES (?,2001,1001,CURRENT_TIMESTAMP)", (sid,),
                )

    @staticmethod
    def addition(option, **fields):
        return {"add_service_id": option["service_id"], "revision": option["revision"], "fields": fields}

    def test_migrated_addition_with_personal_day_only(self):
        from bot import identity_sync

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            identity_sync.prepare(self.db)
        option, = self.full_card()["additions"]
        self.save(self.addition(option, day_offset=2))
        self.assertEqual(self.read()["assembly"]["day_offset"], 2)

    def test_add_and_pair_share_account_and_commit_with_other_edits(self):
        self.allow("assembly", "sound")
        option, = self.full_card(2001)["additions"]
        peer, = option["peers"]
        self.assertEqual((peer["service_id"], peer["local_name"]), ("sound", "Анна"))
        self.assertEqual(set(peer), {"membership_id", "service_id", "service_name", "local_name"})
        task = option["choices"][0]
        addition = self.addition(option, issue_ids=[task["issue_id"]], day_offset=2, short_name="Аня",
                                 limit=[1, 2], peer_id=peer["membership_id"])
        batch = self.save(self.change("kitchen", day_offset=-1), addition, actor=2001)
        self.assertEqual(self.events, [True])
        self.assertEqual(self.read(2001)["kitchen"]["day_offset"], -1)
        saved = self.read(2001)["assembly"]
        self.assertEqual(saved["tasks"], [task])
        self.assertEqual((saved["day_offset"], saved["month_max"], saved["short_name"]), (2, 2, "Аня"))
        self.assertEqual(saved["peer_id"], peer["membership_id"])
        self.assertEqual(self.registry.member_together("sound", "Анна"), {"service_id": "assembly", "name": "Анна"})
        self.assertEqual(self.registry.list_service_members("assembly")[0]["telegram_id"], 3001)
        row, = self.db.execute(
            "SELECT details_json FROM configuration_audit WHERE action='team_card_saved' AND service_id='assembly'"
        ).fetchone()
        audit = json.loads(row)
        self.assertEqual(audit["batch"], batch)
        self.assertIsNone(audit["before"])
        self.assertEqual(audit["after"]["peer_id"], peer["membership_id"])
        with self.assertRaises(StaleCard):
            self.save(addition, actor=2001)
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    def test_add_without_tasks_and_exclude_original_in_same_batch(self):
        option, = self.full_card()["additions"]
        self.save(self.change("kitchen", exclude=True), self.addition(option))
        self.assertFalse(self.registry.list_service_members("kitchen"))
        self.assertEqual(self.registry.list_service_members("assembly")[0]["telegram_id"], 3001)
        self.assertEqual(self.db.execute(
            "SELECT count(DISTINCT user_id) FROM memberships WHERE service_id IN ('kitchen','assembly')",
        ).fetchone()[0], 1)

    def test_add_rejects_revocation_forgery_and_unverified_binding(self):
        self.assertFalse(self.full_card(2001)["additions"])
        self.allow("assembly")
        option, = self.full_card(2001)["additions"]
        with self.assertRaises(ValueError):
            self.save(self.addition(option, telegram_id=3002), actor=2001)
        with self.assertRaises(ValueError):
            self.save(self.addition(option, exclude=True), actor=2001)
        with self.assertRaises(ValueError):
            self.save(self.addition(option, issue_ids=[self.initial["sound"]["tasks"][0]["issue_id"]]))
        self.db.execute("DELETE FROM service_admins WHERE service_id='assembly'")
        self.db.commit()
        with self.assertRaises(PermissionError):
            self.save(self.addition(option), actor=2001)
        self.db.execute("UPDATE service_members SET telegram_id=NULL WHERE service_id='kitchen'")
        self.db.commit()
        self.assertFalse(self.full_card()["additions"])
        self.assertFalse(self.registry.list_service_members("assembly"))
        self.assertFalse(self.events)

    def test_add_refuses_existing_names_or_accounts_and_unowned_schedules(self):
        option, = self.full_card()["additions"]
        slots = json.dumps({"2027-01-03": {"A": ["Анна"]}})
        for sql, args in (
            ("INSERT INTO service_members(service_id,name,telegram_id,source,updated_at) "
             "VALUES ('assembly','Анна',NULL,'manual',CURRENT_TIMESTAMP)", ()),
            ("INSERT INTO service_members(service_id,name,telegram_id,source,updated_at) "
             "VALUES ('assembly','Анна',9001,'manual',CURRENT_TIMESTAMP)", ()),
            ("INSERT INTO responsible_contacts(service_id,task,name,telegram_id,updated_by,updated_at) "
             "VALUES ('assembly','X','Другая запись',3001,1001,CURRENT_TIMESTAMP)", ()),
            ("INSERT INTO schedule_plans(service_id,month,dates_json,tasks_json,slots_json,approved_json,updated_at) "
             "VALUES ('assembly','2027-01','[]','[]','{}',?,CURRENT_TIMESTAMP)", (slots,)),
        ):
            with self.subTest(sql=sql):
                self.db.execute(sql, args)
                self.db.commit()
                before = list(self.db.iterdump())
                with self.assertRaises(StaleCard):
                    self.save(self.addition(option))
                self.assertEqual(before, list(self.db.iterdump()))
                for table in ("service_members", "responsible_contacts", "schedule_plans"):
                    self.db.execute(f"DELETE FROM {table} WHERE service_id='assembly'")
                self.db.commit()
        self.assertFalse(self.events)

    def test_bad_archived_plan_blocks_only_its_addition_candidate(self):
        self.allow("assembly", "broadcast")
        options = {s["service_id"]: s for s in self.full_card(2001)["additions"]}
        self.assertEqual(set(options), {"assembly", "broadcast"})
        with self.db:
            self.db.execute(
                "INSERT INTO schedule_plans(service_id,month,dates_json,tasks_json,slots_json,updated_at) "
                "VALUES ('assembly','2025-01','[]','[]','{}',CURRENT_TIMESTAMP)"
            )
        for slots, approved in (
            ("invalid", None), ("", None), ("{}", "invalid"), ("[]", None), ("{}", "null"),
            ('{"2025-01-05":[]}', None), ("{}", '{"2025-01-05":{"A":"Другой"}}'),
            ('{"2025-01-05":{"A":[42]}}', None),
        ):
            with self.subTest(slots=slots, approved=approved):
                with self.db:
                    self.db.execute(
                        "UPDATE schedule_plans SET slots_json=?,approved_json=? WHERE service_id='assembly'",
                        (slots, approved),
                    )
                    backfill_catalog(self.db)
                card = self.full_card(2001)
                self.assertEqual([s["service_id"] for s in card["additions"]], ["broadcast"])
                with self.assertRaises(StaleCard):
                    self.save(self.addition(options["assembly"]), actor=2001)
        self.assertFalse(self.registry.list_service_members("assembly"))
        self.save(self.change("kitchen", day_offset=-1), actor=2001)
        self.assertEqual(self.read(2001)["kitchen"]["day_offset"], -1)
        with self.db:
            self.db.execute(
                "UPDATE schedule_plans SET slots_json=?,approved_json=NULL WHERE service_id='assembly'",
                (json.dumps({"2025-01-05": {"A": ["Другой"]}}),),
            )
            backfill_catalog(self.db)
        self.assertEqual({s["service_id"] for s in self.full_card(2001)["additions"]}, set(options))

    def test_pair_read_permissions_then_remove_and_rollback(self):
        self.allow("sound")
        self.initial = self.read(2001)
        peer, = self.initial["kitchen"]["peers"]
        self.assertNotEqual(peer["membership_id"], self.initial["sound"]["membership_id"])
        with self.assertRaises(PermissionError):
            self.save(self.change("kitchen", peer_id=self.initial["sound"]["membership_id"]), actor=2001)
        before = list(self.db.iterdump())
        with self.assertRaises(ValueError):
            self.save(self.change("kitchen", peer_id=peer["membership_id"]),
                      self.change("sound", limit=[5, 1]), actor=2001)
        self.assertEqual(before, list(self.db.iterdump()))
        self.assertFalse(self.events)
        change = self.change("kitchen", peer_id=peer["membership_id"])
        self.save(change, actor=2001)
        with self.assertRaises(StaleCard):
            self.save(change, actor=2001)
        self.initial = self.read(2001)
        self.assertEqual(self.initial["kitchen"]["peer_id"], peer["membership_id"])
        self.assertFalse(self.initial["sound"]["peers"])
        self.save(self.change("kitchen", peer_id=None), actor=2001)
        self.assertIsNone(self.registry.member_together("sound", "Анна"))
        self.assertFalse(self.read()["kitchen"]["paired"])

    def test_hidden_link_and_lost_peer_access_preserve_pair_and_allow_local_edits(self):
        self.allow("sound")
        self.initial = self.read(2001)
        peer, = self.initial["kitchen"]["peers"]
        self.db.execute("DELETE FROM service_admins WHERE service_id='sound'")
        self.db.commit()
        with self.assertRaises(PermissionError):
            self.save(self.change("kitchen", peer_id=peer["membership_id"]), actor=2001)
        self.save(self.change("kitchen", peer_id=peer["membership_id"]))
        self.initial = self.read(2001)
        section = self.initial["kitchen"]
        self.assertTrue(section["paired"])
        self.assertTrue(section["pair_hidden"])
        self.assertFalse(section["can_pair"])
        self.assertFalse(section["peers"])
        self.assertIsNone(section["peer_id"])
        with self.assertRaises(PermissionError):
            self.save(self.change("kitchen", peer_id=None, short_name="Аня"), actor=2001)
        self.save(self.change("kitchen", short_name="Аня"), actor=2001)
        self.assertEqual(self.read()["kitchen"]["peer_id"], peer["membership_id"])

    def test_global_name_scoped_revision_audit_and_rollback(self):
        card = self.full_card()
        self.assertNotIn("global_name", self.full_card(2001))
        self.assertNotIn("global_revision", self.full_card(2001))
        change = {"global_name": "  Анна   Петрова  ", "revision": card["global_revision"]}
        with self.assertRaises(PermissionError):
            self.save(change, actor=2001)
        for value in (None, True, "", "  ", "Имя\nФамилия", "а" * 81):
            with self.assertRaises(ValueError):
                self.save({**change, "global_name": value})
        original = list(self.db.iterdump())
        option, = card["additions"]
        with self.assertRaises(ValueError):
            self.save(change, self.addition(option), self.change("sound", day_offset=8))
        self.assertEqual(original, list(self.db.iterdump()))
        self.assertFalse(self.events)
        batch = self.save(change, self.change("kitchen", day_offset=3))
        self.assertEqual(self.full_card()["global_name"], "Анна Петрова")
        self.assertEqual(self.read()["kitchen"]["local_name"], "Анна")
        self.assertEqual(self.read()["sound"]["local_name"], "Аня")
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM configuration_audit WHERE action='team_card_saved' "
            "AND json_extract(details_json,'$.batch')=?", (batch,),
        ).fetchone()[0], 2)
        with self.assertRaises(StaleCard):
            self.save(change)

    def test_replace_pair_rechecks_both_identities_and_frees_old_partner(self):
        self.allow("sound")
        self.registry.bind_service_member(1001, "sound", "Ольга", 4001)
        with self.db:
            self.db.execute("BEGIN")
            backfill_catalog(self.db)
        self.initial = self.read(2001)
        peers = {p["local_name"]: p["membership_id"] for p in self.initial["kitchen"]["peers"]}
        self.save(self.change("kitchen", peer_id=peers["Анна"]), actor=2001)
        self.initial = self.read(2001)
        change = self.change("kitchen", peer_id=peers["Ольга"])
        self.save(change, actor=2001)
        self.assertIsNone(self.registry.member_together("sound", "Анна"))
        self.assertEqual(self.registry.member_together("sound", "Ольга"), {"service_id": "kitchen", "name": "Анна"})
        self.initial = self.read(2001)
        self.registry.bind_service_member(1001, "sound", "Анна", 5001)
        before = list(self.db.iterdump())
        with self.assertRaises(PermissionError):
            self.save(self.change("kitchen", peer_id=peers["Анна"]), actor=2001)
        self.assertEqual(before, list(self.db.iterdump()))

    def unbound(self, service, name):
        with self.db:
            self.db.execute("UPDATE services SET enabled=1 WHERE id=?", (service,))
            self.db.execute(
                "INSERT INTO service_members(service_id,name,source,updated_at) "
                "VALUES (?,?,'manual',CURRENT_TIMESTAMP)", (service, name),
            )
            backfill_catalog(self.db)
            return self.db.execute(
                "SELECT membership_id FROM memberships WHERE service_id=? AND local_name=? AND state='active'",
                (service, name),
            ).fetchone()[0]

    def test_unbound_pair_preserves_addition_rules_and_excludes_occupied_members(self):
        self.allow("sound")
        self.registry.bind_service_member(1001, "sound", "Ольга", 4001)
        self.registry.set_member_together(1001, "sound", "Анна", "sound", "Ольга")
        self.key = self.unbound("kitchen", "Мария")
        target = self.unbound("sound", "Наташа")
        self.initial = self.read(2001)
        section = self.initial["kitchen"]
        self.assertTrue(section["can_pair"])
        self.assertEqual({p["local_name"] for p in section["peers"]}, {"Анна", "Аня", "Наташа"})
        self.assertNotIn(("sound", "Анна"), {(p["service_id"], p["local_name"]) for p in section["peers"]})
        self.assertFalse(self.full_card()["additions"])
        with self.assertRaises(PermissionError):
            self.save(self.change("kitchen", peer_id=self.key), actor=2001)
        self.save(self.change("kitchen", peer_id=target), actor=2001)
        self.initial = self.read(2001)
        self.assertEqual(self.initial["kitchen"]["peer_id"], target)
        self.assertEqual(self.registry.member_together("sound", "Наташа"), {"service_id": "kitchen", "name": "Мария"})
        self.assertTrue(self.read(2001)["kitchen"]["can_pair"])
        self.save(self.change("kitchen", peer_id=None), actor=2001)
        self.assertIsNone(self.registry.member_together("sound", "Наташа"))
        self.assertIsNone(self.registry.member_together("kitchen", "Мария"))

    def test_hidden_unbound_partner_and_contested_candidate_do_not_leak_or_overwrite(self):
        self.allow("sound")
        partner = self.unbound("sound", "Наташа")
        other = self.unbound("kitchen", "Мария")
        self.initial = self.read(2001)
        self.assertIn(partner, [p["membership_id"] for p in self.initial["kitchen"]["peers"]])
        self.registry.set_member_together(1001, "sound", "Наташа", "kitchen", "Мария")
        with self.assertRaises(PermissionError):
            self.save(self.change("kitchen", peer_id=partner), actor=2001)
        with self.db:
            self.db.execute("DELETE FROM service_admins WHERE service_id='sound'")
        self.key = other
        self.initial = self.read(2001)
        section = self.initial["kitchen"]
        self.assertTrue(section["pair_hidden"])
        self.assertFalse(section["can_pair"])
        self.assertFalse(section["can_exclude"])
        self.assertFalse(section["peers"])
        self.assertNotIn("Наташа", json.dumps(self.full_card(2001), ensure_ascii=False))
        with self.assertRaises(PermissionError):
            self.save(self.change("kitchen", peer_id=None), actor=2001)
        self.save(self.change("kitchen", day_offset=1), actor=2001)
        self.assertEqual(self.registry.member_together("sound", "Наташа")["name"], "Мария")

    def test_ambiguous_unbound_roster_cannot_be_either_endpoint(self):
        target = self.unbound("kitchen", "Мария")
        with self.db:
            self.db.execute(
                "INSERT INTO responsible_contacts(service_id,task,name,telegram_id,updated_by,updated_at) "
                "VALUES ('kitchen','A','Мария',9999,1001,CURRENT_TIMESTAMP)"
            )
            backfill_catalog(self.db)
        self.initial = self.read(2001)
        self.assertFalse(self.initial["kitchen"]["peers"])
        with self.assertRaises(PermissionError):
            self.save(self.change("kitchen", peer_id=target), actor=2001)
        self.key = target
        self.initial = self.read(2001)
        self.assertFalse(self.initial["kitchen"]["can_pair"])
        self.assertFalse(self.initial["kitchen"]["pair_hidden"])
        self.assertIsNone(self.initial["kitchen"]["revision"])

    def test_paired_telegram_edit_joins_only_active_transactions(self):
        with self.assertRaisesRegex(sqlite3.ProgrammingError, "active transaction"):
            self.registry.set_member_together(1001, "kitchen", "Анна", connection=self.db)

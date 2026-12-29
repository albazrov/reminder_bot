import asyncio
import json
import unittest
from unittest.mock import patch

from bot import identity_sync
from bot.identity_catalog import backfill_catalog
from bot.team_binding import binding_account, binding_info, confirm_binding, preview_binding
from tests.test_team_directory import TeamFixture


class TeamBindingTest(TeamFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.db.execute(
            "INSERT INTO service_members(service_id,name,source,tasks_json,updated_at) "
            "VALUES ('kitchen','Мария','manual','[\"A\"]',CURRENT_TIMESTAMP)"
        )
        self.db.execute(
            "INSERT INTO member_together VALUES ('kitchen','Мария','kitchen','Анна',1001,CURRENT_TIMESTAMP),"
            "('kitchen','Анна','kitchen','Мария',1001,CURRENT_TIMESTAMP)"
        )
        self.db.execute(
            "INSERT INTO username_bindings(service_id,name,username,actor_id,created_at) VALUES "
            "('kitchen','Мария','pending',1001,CURRENT_TIMESTAMP),"
            "('sound','Аня','pending_old',1001,CURRENT_TIMESTAMP)"
        )
        backfill_catalog(self.db)
        self.free = self.db.execute("SELECT membership_id FROM memberships WHERE local_name='Мария'").fetchone()[0]
        identity_sync.prepare(self.db)
        self.db.commit()
        self.events = []
        self.registry.on_change = lambda: self.events.append(True)

    def info(self, actor=1001, key=None):
        with self.db:
            self.db.execute("BEGIN")
            return binding_info(self.registry, self.db, actor, key or self.key)

    def args(self, actor=1001, key=None, target=889900, username="new_user"):
        revision = self.info(actor, key)["revision"]
        return self.registry, actor, key or self.key, revision, target, username

    def rows(self, query):
        return [tuple(row) for row in self.db.execute(query)]

    def check_consistency(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            before = self.db.total_changes
            backfill_catalog(self.db)
            self.assertEqual(self.db.total_changes, before)
            for stage in identity_sync.STAGES:
                self.assertEqual(stage.discrepancies(self.db), [])
            self.assertEqual(self.rows("PRAGMA integrity_check"), [("ok",)])
            self.assertFalse(self.rows("PRAGMA foreign_key_check"))
            self.assertFalse(self.rows("SELECT * FROM identity_pending"))
            self.assertFalse(self.rows(
                "SELECT 1 FROM identity_review JOIN identity_sources USING(source_id) "
                "WHERE reason='account_changed' AND retired_at IS NULL"
            ))

    def test_first_binding_keeps_original_membership_and_pair(self):
        prior = self.rows("SELECT membership_id,user_id FROM memberships ORDER BY membership_id")
        pair = self.rows("SELECT * FROM together_links")
        self.assertTrue(pair)
        args = self.args(actor=2001, key=self.free, username="")
        self.assertFalse(self.info(2001, self.free)["bound"])
        self.assertIsNone(binding_account(self.db, self.free))
        before = list(self.db.iterdump())
        preview = preview_binding(*args)
        self.assertIn("Привязать Telegram", preview["text"])
        self.assertIn("…9900", preview["text"])
        self.assertEqual(before, list(self.db.iterdump()))
        confirm_binding(*args, preview["token"])
        self.assertEqual(self.events, [True])
        self.assertEqual(binding_account(self.db, self.free), 889900)
        self.assertEqual(self.rows("SELECT membership_id,user_id FROM memberships ORDER BY membership_id"), prior)
        self.assertEqual(self.rows("SELECT * FROM together_links"), pair)
        self.assertEqual(self.registry.list_user_tasks(889900, "kitchen"), ["A"])
        self.assertIsNone(self.registry.username_binding("kitchen", "Мария"))
        self.assertEqual(self.rows(
            "SELECT u.state FROM users u JOIN user_accounts a USING(user_id) WHERE a.external_id='889900'"
        ), [("active",)])
        self.check_consistency()

    def test_change_moves_preferences_preserving_rules_receipts_votes_and_admin_rights(self):
        with self.registry._connection() as db:
            db.execute("INSERT INTO service_admins(service_id,telegram_id,created_by,created_at) "
                       "VALUES ('sound',3001,1001,CURRENT_TIMESTAMP)")
            db.execute("INSERT INTO user_notification_prefs(service_id,actor_id,enabled) VALUES ('kitchen',3001,1)")
            db.execute("INSERT INTO user_reminder_texts(id,actor_id,service_id,task) VALUES (9,3001,'kitchen','A')")
            db.execute("INSERT INTO user_reminder_schedules(id,text_id,reminder_days,reminder_time) "
                       "VALUES (7,9,1,'10:10')")
            db.execute("INSERT INTO user_reminder_deliveries VALUES (7,'2027-01-03',CURRENT_TIMESTAMP)")
            db.execute("INSERT INTO user_month_summaries VALUES (3001,1,2,'10:00',CURRENT_TIMESTAMP)")
            db.execute("INSERT INTO month_summary_deliveries VALUES (3001,'2027-01',CURRENT_TIMESTAMP)")
            db.execute("INSERT INTO readiness_runs(id,service_id,month,status,created_at) "
                       "VALUES (1,'sound','2027-01','open',CURRENT_TIMESTAMP)")
            db.execute("INSERT INTO readiness_answers(run_id,telegram_id,dates_json,answered_at) "
                       "VALUES (1,3001,'[]',CURRENT_TIMESTAMP)")
        self.registry.note_seen_username(3001, "old_user")
        self.events.clear()
        stable = ("memberships", "membership_periods", "together_links", "member_together", "service_admins",
                  "readiness_answers", "identity_votes", "month_summary_deliveries", "user_reminder_deliveries",
                  "user_reminder_schedules", "membership_issues")
        before = {table: self.rows(f"SELECT * FROM {table}") for table in stable}
        args = self.args()
        preview = preview_binding(*args)
        self.assertIn("@old_user", preview["text"])
        self.assertIn("@new_user", preview["text"])
        self.assertIn("права администратора", preview["text"])
        self.assertNotIn("889900", preview["text"])
        confirm_binding(*args, preview["token"])
        self.assertEqual(self.events, [True])
        self.assertEqual(self.rows("SELECT actor_id FROM user_notification_prefs"), [(889900,)])
        self.assertEqual(self.rows("SELECT id,actor_id FROM user_reminder_texts"), [(9, 889900)])
        self.assertTrue(self.registry.get_month_summary(889900)["enabled"])
        self.assertFalse(self.registry.get_month_summary(3001)["enabled"])
        self.assertEqual(self.rows("SELECT DISTINCT telegram_id FROM responsible_contacts"), [(889900,)])
        self.assertEqual(self.rows("SELECT service_id FROM service_members WHERE telegram_id=889900 ORDER BY 1"),
                         [("kitchen",), ("sound",)])
        self.assertIsNone(self.registry.username_binding("sound", "Аня"))
        self.assertEqual(self.rows("SELECT 1 FROM service_members WHERE telegram_id=3001"), [])
        self.assertEqual(before, {table: self.rows(f"SELECT * FROM {table}") for table in stable})
        old, new = self.rows(
            "SELECT account_id,user_id,valid_from,valid_to FROM user_accounts "
            "WHERE external_id IN ('3001','889900') ORDER BY account_id"
        )
        self.assertEqual(old[1], new[1])
        self.assertEqual(old[3], new[2])
        self.assertIsNone(new[3])
        (actor, raw), = self.rows(
            "SELECT actor_id,details_json FROM configuration_audit WHERE action='team_telegram_bound'"
        )
        change = json.loads(raw)
        self.assertEqual((actor, change["before"], change["after"], change["user_id"]), (1001, old[0], new[0], old[1]))
        self.assertEqual(self.rows(
            "SELECT actor_telegram_id FROM identity_operations WHERE origin='team_telegram_bound'"
        ), [(1001,)])
        self.check_consistency()
        with self.assertRaises((ValueError, PermissionError)):
            confirm_binding(*args, preview["token"])

    def test_limited_admin_sees_only_status_and_revocation_invalidates_confirmation(self):
        self.registry.note_seen_username(3001, "private_name")
        self.assertEqual(self.info(2001), dict(bound=True, username="", can_bind=False, revision=None,
                                               services=[], admin_warning=False))
        with self.assertRaises(PermissionError):
            preview_binding(*self.args(actor=2001))
        self.registry.add_service_admin(1001, "sound", 2001)
        args = self.args(actor=2001)
        preview = preview_binding(*args)
        self.registry.remove_service_admin(1001, "sound", 2001)
        with self.assertRaises(PermissionError):
            confirm_binding(*args, preview["token"])
        self.assertEqual(binding_account(self.db, self.key), 3001)

    def test_stale_selection_changed_username_occupied_target_and_card_edits(self):
        args = self.args()
        token = preview_binding(*args)["token"]
        for target in (3001, 3002, True, 0, 2**64):
            with self.subTest(target=target), self.assertRaises(ValueError):
                preview_binding(*self.args(target=target))
        for changed in (self.args(target=200000), self.args(username="another")):
            with self.assertRaises(ValueError):
                confirm_binding(*changed, token)
        self.registry.note_seen_username(889900, "another")
        with self.assertRaises(ValueError):
            confirm_binding(*args, token)
        token = preview_binding(*args)["token"]
        self.registry.set_service_member_day(1001, "sound", "Аня", -3)
        with self.assertRaises(ValueError):
            confirm_binding(*args, token)
        args = self.args()
        token = preview_binding(*args)["token"]
        self.registry.bind_service_member(1001, "sound", "Другой", 889900)
        with self.assertRaises(ValueError):
            confirm_binding(*args, token)
        self.assertEqual(binding_account(self.db, self.key), 3001)

    def test_conflict_review_and_matching_usernames(self):
        self.registry.note_seen_username(3001, "new_user")
        text = preview_binding(*self.args(target=12343001))["text"]
        self.assertIn("…3001", text)
        self.assertIn("…43001", text)
        self.registry.bind_service_member(1001, "sound", "Ещё одно имя", 3001)
        self.assertFalse(self.info()["can_bind"])
        with self.assertRaises(ValueError):
            preview_binding(*self.args())

    def test_retained_excel_row_needs_permission_and_does_not_reactivate(self):
        with self.registry._connection() as db:
            db.execute("UPDATE service_members SET source='excel',in_list=0 WHERE name='Аня'")
        self.assertFalse(self.info(2001)["can_bind"])
        args = self.args()
        confirm_binding(*args, preview_binding(*args)["token"])
        self.assertEqual(self.rows(
            "SELECT m.state,r.telegram_id,r.source,r.in_list FROM memberships m "
            "JOIN service_members r ON r.service_id=m.service_id AND r.name=m.local_name WHERE r.name='Аня'"
        ), [("inactive", 889900, "excel", 0)])
        self.check_consistency()

    def test_return_to_previous_account_keeps_periods_and_exclusion_closes_last(self):
        for target in (889900, 3001):
            args = self.args(target=target)
            confirm_binding(*args, preview_binding(*args)["token"])
        self.assertEqual(self.rows(
            "SELECT external_id,valid_to IS NULL FROM user_accounts "
            "WHERE external_id IN ('3001','889900') ORDER BY account_id"
        ), [("3001", 0), ("889900", 0), ("3001", 1)])
        self.registry.remove_service_member(1001, "sound", "Аня")
        self.registry.remove_service_member(1001, "kitchen", "Анна")
        self.assertFalse(self.rows(
            "SELECT 1 FROM user_accounts WHERE external_id='3001' AND valid_to IS NULL"
        ))
        with self.assertRaises(ValueError):
            preview_binding(*self.args(key=self.free, target=3001))
        self.check_consistency()

    def test_conflicting_target_settings_are_never_overwritten(self):
        args = self.args()
        token = preview_binding(*args)["token"]
        self.registry.set_month_summary(889900, enabled=True)
        before = list(self.db.iterdump())
        with self.assertRaises(ValueError):
            confirm_binding(*args, token)
        self.assertEqual(before, list(self.db.iterdump()))

    def test_old_menu_and_waiting_username_cannot_bypass_a_change(self):
        # Simulate a callback already read into memory before the upgrade.
        queued = self.db.execute("SELECT * FROM username_bindings WHERE username='pending_old'").fetchone()
        self.assertIsNotNone(queued)
        self.assertEqual(self.registry.take_username_bindings("pending_old"), [])
        args = self.args()
        confirm_binding(*args, preview_binding(*args)["token"])
        before = list(self.db.iterdump())
        with self.assertRaises(ValueError):
            self.registry.add_username_binding(1001, "sound", "Аня", "", "old_handle")
        for flag in ("from_assignment", "from_username"):
            with self.subTest(flag=flag):
                options = {flag: True}
                with self.assertRaises(ValueError):
                    self.registry.bind_service_member(
                        queued["actor_id"], queued["service_id"], queued["name"], 3001, **options,
                    )
                with self.assertRaises(ValueError):
                    self.registry.set_responsible_contact(1001, "kitchen", "A", "Анна", 3001, **options)
                with self.assertRaises(ValueError):
                    self.registry.bind_service_member(1001, "sound", "Новое имя", 3001, **options)
                with self.assertRaises(ValueError):
                    self.registry.bind_service_member(1001, "kitchen", "Мария", 3002, **options)
        self.assertEqual(before, list(self.db.iterdump()))

    def test_old_menu_first_binding_keeps_catalog_owner(self):
        prior = self.rows("SELECT membership_id,user_id FROM memberships ORDER BY membership_id")
        self.registry.set_responsible_contact(2001, "kitchen", "A", "Мария", 62222, from_assignment=True)
        self.assertEqual(binding_account(self.db, self.free), 62222)
        self.assertEqual(self.rows("SELECT membership_id,user_id FROM memberships ORDER BY membership_id"), prior)
        self.check_consistency()

    def test_confirmed_return_after_last_exclusion_reuses_owner_and_opens_new_periods(self):
        self.registry.bind_service_member(2001, "kitchen", "Мария", 62222, from_assignment=True)
        prior = self.rows("SELECT membership_id,user_id FROM memberships ORDER BY membership_id")
        for by_task in (False, True):
            self.registry.remove_service_member(2001, "kitchen", "Мария")
            before = list(self.db.iterdump())
            for options in (dict(from_readiness=True), dict(from_username=True)):
                with self.assertRaises(ValueError):
                    self.registry.bind_service_member(2001, "kitchen", "Мария", 62222, **options)
            with self.assertRaises(ValueError):
                self.registry.bind_service_member(2001, "kitchen", "Другое имя", 62222, from_assignment=True)
            with self.assertRaises(PermissionError):
                self.registry.bind_service_member(9999, "kitchen", "Мария", 62222, from_assignment=True)
            self.assertEqual(before, list(self.db.iterdump()))
            if by_task:
                self.registry.set_responsible_contact(2001, "kitchen", "A", "Мария", 62222, from_assignment=True)
            else:
                self.registry.bind_service_member(2001, "kitchen", "Мария", 62222, tasks=["A"], from_assignment=True)
            self.assertEqual(binding_account(self.db, self.free), 62222)
            self.assertEqual(self.registry.list_user_tasks(62222, "kitchen"), ["A"])
            self.assertEqual(self.rows("SELECT membership_id,user_id FROM memberships ORDER BY membership_id"), prior)
            self.assertFalse(self.rows("SELECT 1 FROM service_member_exclusions"))
            self.check_consistency()
        for table, condition in (("user_accounts", "external_id='62222'"),
                                 ("membership_periods", f"membership_id={self.free}")):
            self.assertEqual(self.rows(
                f"SELECT valid_to IS NULL FROM {table} WHERE {condition} ORDER BY rowid"
            ), [(0,), (0,), (1,)])

    def test_exclusion_cannot_restore_an_account_replaced_in_another_service(self):
        self.registry.remove_service_member(2001, "kitchen", "Анна")
        key, = self.rows("SELECT membership_id FROM memberships WHERE local_name='Аня'")[0]
        args = self.args(key=key)
        confirm_binding(*args, preview_binding(*args)["token"])
        self.registry.remove_service_member(1001, "sound", "Аня")
        before = list(self.db.iterdump())
        with self.assertRaises(ValueError):
            self.registry.bind_service_member(2001, "kitchen", "Анна", 3001, from_assignment=True)
        self.assertEqual(before, list(self.db.iterdump()))
        self.check_consistency()

    def test_confirmed_return_rejects_an_ambiguous_owner(self):
        self.registry.remove_service_member(1001, "sound", "Анна")
        # A previous owner must also block the return when the most recent
        # account and the excluded source match exactly.
        with self.db:
            self.db.execute(
                "INSERT INTO user_accounts(account_id,user_id,provider,external_id,valid_to,verification_source) "
                "SELECT 0,user_id,'telegram','3002',CURRENT_TIMESTAMP,'service_members' "
                "FROM memberships WHERE local_name='Мария'"
            )
        before = list(self.db.iterdump())
        with self.assertRaises(ValueError):
            self.registry.bind_service_member(1001, "sound", "Анна", 3002, from_assignment=True)
        self.assertEqual(before, list(self.db.iterdump()))
        self.check_consistency()

    def test_confirmed_return_rejects_an_unresolved_source(self):
        self.registry.bind_service_member(1001, "sound", "Другое имя", 3002)
        self.registry.remove_service_member(1001, "sound", "Анна")
        self.registry.remove_service_member(1001, "sound", "Другое имя")
        before = list(self.db.iterdump())
        with self.assertRaises(ValueError):
            self.registry.bind_service_member(1001, "sound", "Другое имя", 3002, from_assignment=True)
        self.assertEqual(before, list(self.db.iterdump()))
        self.check_consistency()

    def test_detached_account_cannot_rejoin_from_poll_or_schedule_picker(self):
        args = self.args()
        confirm_binding(*args, preview_binding(*args)["token"])
        day = "2027-01-03"
        self.registry.save_schedule_draft(
            "kitchen", "2027-01", run_id=None, dates=[day],
            tasks=[{"name": "A", "needed": 1}], slots={day: {"A": []}}, last_served={},
        )
        before = list(self.db.iterdump())
        with self.assertRaisesRegex(ValueError, "Проверьте привязку"):
            self.registry.bind_service_member(
                2001, "kitchen", "Новое имя", 3001, tasks=["A"], from_readiness=True,
            )
        with self.assertRaisesRegex(ValueError, "Проверьте привязку"):
            self.registry.set_schedule_slots(
                2001, "kitchen", "2027-01", {day: {"A": ["Новое имя"]}},
                new_members=[dict(name="Новое имя", telegram_id=3001, username="", day=day, task="A")],
            )
        self.assertEqual(before, list(self.db.iterdump()))
        self.check_consistency()

    def test_poll_first_binding_keeps_catalog_owner_and_pair(self):
        owners = self.rows("SELECT membership_id,user_id FROM memberships ORDER BY membership_id")
        pairs = self.rows("SELECT * FROM together_links")
        self.registry.bind_service_member(
            2001, "kitchen", "Мария", 62222, tasks=["A"], from_readiness=True,
        )
        self.assertEqual(binding_account(self.db, self.free), 62222)
        self.assertEqual(self.rows("SELECT membership_id,user_id FROM memberships ORDER BY membership_id"), owners)
        self.assertEqual(self.rows("SELECT * FROM together_links"), pairs)
        self.check_consistency()

    def test_deferred_first_binding_keeps_catalog_owner(self):
        prior = self.rows("SELECT membership_id,user_id FROM memberships ORDER BY membership_id")
        self.registry.bind_service_member(2001, "kitchen", "Мария", 62222, "pending", from_username=True)
        self.assertEqual(binding_account(self.db, self.free), 62222)
        self.assertEqual(self.rows("SELECT membership_id,user_id FROM memberships ORDER BY membership_id"), prior)
        self.check_consistency()

    def test_projection_failure_rolls_back_every_table(self):
        args = self.args()
        token = preview_binding(*args)["token"]
        before = list(self.db.iterdump())
        with patch.object(identity_sync.identity_relations, "sync", side_effect=RuntimeError("test")):
            with self.assertRaises(RuntimeError):
                confirm_binding(*args, token)
        self.assertEqual(before, list(self.db.iterdump()))
        self.assertFalse(self.events)


class LegacyConfirmationTest(unittest.TestCase):
    def setUp(self):
        from tests.test_handlers import ServiceManagementHandlerTest

        self.fixture = ServiceManagementHandlerTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_add_member_confirmation_returns_excluded_account(self):
        from bot.identity_rehearsal import prepare_test_catalog

        async def run():
            fixture = self.fixture
            await fixture.open_members()
            prepare_test_catalog(fixture.registry, revision="a" * 40)
            with fixture.registry._connection() as db:
                key, = db.execute(
                    "SELECT membership_id FROM memberships WHERE service_id='sound' AND local_name='Алексей'"
                ).fetchone()
            fixture.registry.remove_service_member(67890, "sound", "Алексей")
            message = fixture.message(67890, "/service_contact sound")
            await fixture.message_handler("on_service_contact")(message)
            await fixture.press_contact(message, "➕ Добавить участника")
            await fixture.type_text("Алексей")
            prompt = await fixture.type_text("11111")
            with fixture.registry._connection() as db:
                self.assertIsNone(binding_account(db, key))
            await fixture.press_inline(prompt, "✅ Подтвердить", "on_shared_admin_confirmation")
            with fixture.registry._connection() as db:
                self.assertEqual(binding_account(db, key), 11111)

        asyncio.run(run())

    def test_known_username_cannot_replace_existing_account_through_old_menu(self):
        from bot.identity_rehearsal import prepare_test_catalog

        async def run():
            fixture = self.fixture
            members = await fixture.open_members()
            prepare_test_catalog(fixture.registry, revision="a" * 40)
            fixture.registry.note_seen_username(77777, "another_user")
            await fixture.open_person(members.message, "✅ Алексей · @alex")
            prompt = await fixture.type_text("@another_user")
            result = await fixture.press_inline(prompt, "✅ Подтвердить", "on_shared_admin_confirmation")
            self.assertIn("Аккаунт уже привязан", result.message.answer.await_args.args[0])
            self.assertEqual(fixture.registry.get_responsible_contact("sound", "Микшер", "Алексей")["telegram_id"],
                             11111)

        asyncio.run(run())

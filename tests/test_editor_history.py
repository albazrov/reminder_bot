"""Schedule history uses immutable versions, never a reconstruction from today's roster."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bot import identity_catalog, identity_sync
from bot.editor_history import history
from bot.schedule_editor import execute
from bot.service_registry import ServiceRegistry


DAY = "2027-01-03"
MONTH = "2027-01"


class EditorHistoryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        registry = ServiceRegistry(Path(directory.name) / "registry.sqlite3")
        registry.initialize(1001, -10001)
        self.registry = registry
        self.db = registry._connect()
        self.addCleanup(self.db.close)
        self.db.execute("BEGIN IMMEDIATE")
        identity_catalog.create_catalog(self.db)
        self.db.execute(
            "INSERT INTO service_admins(service_id,telegram_id,display_name,created_by,created_at) VALUES "
            "('sound',7111222333,'Мария',1001,CURRENT_TIMESTAMP),"
            "('kitchen',7111222333,'Скрытое имя',1001,CURRENT_TIMESTAMP)"
        )

    def install(self):
        identity_catalog.backfill_catalog(self.db)
        identity_sync.prepare(self.db)

    def sync(self, origin, minute, actor=7111222333):
        with patch.object(identity_sync, "_stamp", return_value=f"2026-12-28T15:{minute:02}:00+00:00"):
            identity_sync.sync(self.db, actor=actor, origin=origin)

    def draft(self, name="Ирина", service="sound", month=MONTH, run=1):
        self.db.execute(
            "INSERT INTO schedule_plans(service_id,month,run_id,dates_json,tasks_json,slots_json,updated_at) "
            "VALUES (?,?,?,?,?,?,'2026-12-19T22:04:00+00:00')",
            (service, month, run, json.dumps([DAY]), json.dumps([{"name": "звук"}]),
             json.dumps({DAY: {"звук": [name]}})),
        )

    def approve(self):
        self.db.execute(
            "UPDATE schedule_plans SET approved_json=slots_json, approved_tasks_json=tasks_json, "
            "approved_at='2026-12-24T11:22:00Z',approved_by=7111222333,editor_draft=0 "
            "WHERE service_id='sound' AND month=?", (MONTH,),
        )

    def test_editor_checks_access_and_reads_only_saved_snapshots_before_projection(self):
        self.draft()
        self.approve()
        self.db.execute("UPDATE services SET enabled=1 WHERE id='sound'")
        self.db.commit()
        payload = {"action": "history", "before": 0}
        with self.assertRaises(PermissionError):
            execute(self.registry, 9999, "sound", MONTH, payload)
        with self.assertRaises(ValueError):
            execute(self.registry, 1001, "sound", MONTH, dict(payload, operations=[{"op": "replace"}]))
        saved = execute(self.registry, 7111222333, "sound", MONTH, payload)
        self.assertEqual([item["time"] for item in saved["items"]], ["24.12.2026 14:22", "20.12.2026 01:04"])
        self.db.execute("DELETE FROM service_admins WHERE service_id='sound'")
        self.db.commit()
        with self.assertRaises(PermissionError):
            execute(self.registry, 7111222333, "sound", MONTH, payload)

    def test_scoped_creation_recalculation_edit_and_approval_without_duplicate_streams(self):
        self.install()
        self.draft()
        self.draft("Чужая задача", "kitchen")
        self.draft("Другой месяц", month="2027-02")
        self.sync("poll", 0, actor=None)
        self.db.execute("UPDATE schedule_plans SET run_id=2 WHERE service_id='sound' AND month=?", (MONTH,))
        self.sync("poll", 1)
        self.db.execute(
            "UPDATE schedule_plans SET slots_json=?,editor_draft=1 WHERE service_id='sound' AND month=?",
            (json.dumps({DAY: {"звук": ["Анна · 7999000333"]}}), MONTH),
        )
        self.sync("web_save", 2)
        self.approve()
        self.sync("web_approve", 3)
        before = self.db.total_changes
        result = history(self.db, "sound", MONTH, 0)
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual(result["next"], 0)
        approved, edit, recalc, first = result["items"]
        self.assertEqual(first["author"], "Система")
        self.assertEqual(first["title"], "Создан черновик по опросу")
        self.assertEqual(first["time"], "28.12.2026 18:00")
        self.assertEqual(recalc["title"], "Пересчитан черновик по опросу")
        self.assertEqual(recalc["author"], "Мария")
        self.assertEqual(recalc["details"], [])
        self.assertEqual(edit["title"], "Правка черновика")
        self.assertEqual(edit["details"], ["03.01 · звук · Ирина → Анна"])
        self.assertEqual(approved["title"], "График утверждён")
        self.assertEqual(approved["author"], "Мария")
        public = json.dumps(result, ensure_ascii=False)
        for hidden in ("Чужая задача", "Другой месяц", "Скрытое имя", "7111222333", "7999000333",
                       "operation_id", "version_id"):
            self.assertNotIn(hidden, public)

    def test_baseline_uses_only_original_timestamps_and_never_treats_import_as_an_edit(self):
        self.draft(run=None)
        self.approve()
        self.db.execute(
            "UPDATE schedule_plans SET message_id=7222111000,baseline_json=?",
            (json.dumps({"slots": {DAY: {"звук": ["Не публикация"]}}}),),
        )
        self.install()
        items = history(self.db, "sound", MONTH, 0)["items"]
        approved, draft = items
        self.assertEqual(approved["time"], "24.12.2026 14:22")
        self.assertEqual(approved["author"], "Мария")
        self.assertEqual(draft["time"], "20.12.2026 01:04")
        self.assertEqual(draft["author"], "Автор неизвестен")
        self.assertIn("без опроса", draft["title"])
        self.assertEqual([item["details"] for item in items], [[], []])

    def test_auto_unknown_author_date_change_and_deletion(self):
        self.install()
        self.draft(run=None)
        self.sync("auto", 0, actor=7999222111)
        self.db.execute("UPDATE schedule_plans SET days_json=?", (json.dumps({DAY: {"Ирина": -3}}),))
        self.sync("manual", 1)
        self.db.execute("DELETE FROM schedule_plans")
        self.sync("manual", 2)
        deleted, edit, first = history(self.db, "sound", MONTH, 0)["items"]
        self.assertEqual(first["title"], "Создан черновик без опроса")
        self.assertEqual(first["author"], "Автор неизвестен")
        self.assertEqual(edit["details"], ["31.12 · звук · Ирина · перенос с 03.01"])
        self.assertEqual(deleted["title"], "Черновик удалён")
        self.assertIn("Снято назначение", deleted["details"][0])

    def test_import_of_excel_approval_is_one_saved_event(self):
        self.install()
        self.draft(run=None)
        self.db.execute("UPDATE schedule_plans SET source='excel'")
        self.approve()
        self.sync("excel", 0)
        approved, = history(self.db, "sound", MONTH, 0)["items"]
        self.assertIn("Excel", approved["title"])
        self.assertEqual(approved["author"], "Мария")

    def test_replacements_include_archives_and_follow_the_source_sunday_across_years(self):
        self.install()
        self.db.execute(
            "INSERT INTO service_replacement_history(service_id,event_date,task,old_name,new_name,source,username,"
            "created_by,created_at,source_sunday) VALUES "
            "('sound','2026-12-31','звук','Анна · 7999000123','Мария','poll','',NULL,'2026-12-28 15:10:00',?)",
            (DAY,),
        )
        self.db.execute(
            "INSERT INTO service_replacements(service_id,event_date,task,old_name,new_name,source,created_by,created_at,"
            "source_sunday) VALUES "
            "('sound','2026-12-31','звук','Анна · 7999000123','Оля','admin',7111222333,'2026-12-28 15:20:00',?),"
            "('sound','2027-01-10','звук','А','Б','admin',NULL,'2026-12-28 15:21:00',NULL),"
            "('sound','2027-01-01','звук','А','В','admin',NULL,'2026-12-28 15:25:00','2026-12-27'),"
            "('kitchen','2027-01-10','звук','А','Г','admin',NULL,'2026-12-28 15:29:00',NULL)", (DAY,),
        )
        self.sync("replacement", 30)
        legacy, current, previous = history(self.db, "sound", MONTH, 0)["items"]
        self.assertEqual(legacy["author"], "Автор неизвестен")
        self.assertEqual(current["time"], "28.12.2026 18:20")
        self.assertEqual(current["author"], "Мария")
        self.assertEqual(current["details"], ["31.12 · звук · Анна → Оля"])
        self.assertEqual(previous["title"], "Замена по опросу")
        self.assertEqual(previous["author"], "Система")
        self.assertEqual(previous["details"], ["31.12 · звук · Анна → Мария"])
        self.assertEqual(len(history(self.db, "sound", "2026-12", 0)["items"]), 1)

    def test_equal_timestamps_stay_ordered_when_a_replacement_is_archived(self):
        self.install()
        self.db.executemany(
            "INSERT INTO service_replacements(service_id,event_date,task,old_name,new_name,source,created_at) "
            "VALUES ('sound','2027-01-03','звук',?,'Анна','admin','2026-12-28 15:10:00')",
            [(f"Участник {index}",) for index in range(21)],
        )
        first = history(self.db, "sound", MONTH, 0)
        tail = history(self.db, "sound", MONTH, first["next"])
        self.assertEqual(len(tail["items"]), 1)
        self.db.execute(
            "INSERT INTO service_replacement_history SELECT service_id,event_date,task,old_name,new_name,"
            "telegram_id,username,source,created_by,created_at,source_sunday FROM service_replacements "
            "WHERE old_name='Участник 20'"
        )
        self.db.execute("DELETE FROM service_replacements WHERE old_name='Участник 20'")
        self.assertEqual(history(self.db, "sound", MONTH, first["next"]), tail)

    def test_cursor_survives_newer_saves_and_rejects_malformed_or_foreign_tokens(self):
        self.install()
        self.assertEqual(history(self.db, "sound", MONTH, 0), {"items": [], "next": 0})
        self.draft()
        self.sync("poll", 0)
        for number in range(1, 21):
            self.db.execute("UPDATE schedule_plans SET run_id=?", (number + 1,))
            self.sync("poll", number)
        first = history(self.db, "sound", MONTH, 0)
        self.assertEqual(len(first["items"]), 20)
        self.assertTrue(0 < first["next"] < 2**53)
        self.db.execute("UPDATE schedule_plans SET run_id=90")
        self.sync("poll", 30)
        tail = history(self.db, "sound", MONTH, first["next"])
        self.assertEqual([event["time"] for event in tail["items"]], ["28.12.2026 18:00"])
        self.assertEqual(tail["next"], 0)
        with self.assertRaises(ValueError):
            history(self.db, "kitchen", MONTH, first["next"])
        for invalid in (False, None, "1", -1, 2**53, 1.5, []):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                history(self.db, "sound", MONTH, invalid)

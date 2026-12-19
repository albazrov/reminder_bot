import ast
import asyncio
import io
import os
import subprocess
import tarfile
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from bot.service_registry import ServiceRegistry
from bot.system_info import SystemInfo, active_build, read_install_marker, render_system_info, local_resources
from bot.ui import plain_text, render_screen_chunks

A = "a" * 40
B = "b" * 40
C = "c" * 40


class SystemInfoTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.marker = self.root / "installed"
        self.registry = ServiceRegistry(self.root / "private" / "registry.sqlite3")
        self.registry.initialize(1001, -10001)
        self.registry.on_change = Mock()
        self.runtime = SystemInfo("test", "host", "Debian", B, None,
                                  "2026-12-16T10:00:00+00:00", self.marker)

    def write_marker(self, sha, moment="2026-12-16T10:01:00+00:00"):
        self.marker.write_text(sha + "\n")
        epoch = datetime.fromisoformat(moment).timestamp()
        os.utime(self.marker, (epoch, epoch))

    def test_available_ram_and_node_uptime_are_read_locally(self):
        proc = self.root / "proc"
        proc.mkdir()
        (proc / "meminfo").write_text("MemTotal: 2048000 kB\nMemFree: 1 kB\nMemAvailable: 1024000 kB\n")
        (proc / "uptime").write_text("90061.25 12345.0\n")
        stats = local_resources(self.root, proc=proc)
        self.assertEqual(stats["ram_available"], 1024000 * 1024)
        self.assertEqual(stats["ram_total"], 2048000 * 1024)
        self.assertEqual(stats["uptime_seconds"], 90061)
        self.assertGreater(stats["disk_total"], stats["disk_available"])

    def test_unavailable_or_invalid_resources_are_unknown(self):
        proc = self.root / "proc"
        proc.mkdir()
        with patch("bot.system_info.shutil.disk_usage", side_effect=OSError):
            self.assertTrue(all(v is None for v in local_resources(self.root, proc=proc).values()))
        (proc / "meminfo").write_text("MemTotal: 100 kB\nMemAvailable: 101 kB\n")
        (proc / "uptime").write_text("nan 123")
        stats = local_resources(self.root, proc=proc)
        self.assertIsNone(stats["ram_available"])
        self.assertIsNone(stats["uptime_seconds"])
        (proc / "meminfo").unlink()
        (proc / "meminfo").symlink_to(self.marker)
        self.marker.write_text("MemTotal: 100 kB\nMemAvailable: 50 kB\n")
        self.assertIsNone(local_resources(self.root, proc=proc)["ram_total"])

    def test_release_links_resources_and_node_uptime_replace_hex_identifiers(self):
        self.write_marker(B)
        self.registry.store_release_metadata({
            "repository": "albazrov/reminder_bot", "sha": B, "branch": "test", "pr": 165, "issues": [160, 162],
        })
        with patch("bot.system_info.local_resources", return_value={
            "disk_total": 10 * 1024**3, "disk_available": 3 * 1024**3,
            "ram_total": 2 * 1024**3, "ram_available": 1024**3, "uptime_seconds": 90061,
        }), patch("bot.release_info.fetch_release", new=AsyncMock()) as fetch:
            data = self.runtime.snapshot(self.registry)
            text = render_system_info(data, ZoneInfo("Europe/Berlin"))
        fetch.assert_not_awaited()
        html = "".join(render_screen_chunks(text))
        self.assertIn('href="https://github.com/albazrov/reminder_bot/pull/165"', html)
        for number in (160, 162):
            self.assertIn(f'href="https://github.com/albazrov/reminder_bot/issues/{number}"', html)
        self.assertNotIn(B, plain_text(text))
        self.assertIn("Диск: свободно 3,0 ГиБ из 10,0 ГиБ", text)
        self.assertIn("RAM: доступно 1,0 ГиБ из 2,0 ГиБ", text)
        self.assertIn("Узел работает: 01 дн. 01 ч. 01 мин.", text)

    def test_metadata_refresh_is_background_cached_and_does_not_notify_registry(self):
        self.write_marker(B)
        value = {"repository": "albazrov/reminder_bot", "sha": B, "branch": "test", "pr": 163, "issues": [162]}
        with patch("bot.release_info.fetch_release", new=AsyncMock(return_value=value)) as fetch:
            asyncio.run(self.runtime.refresh_release_metadata(self.registry))
            asyncio.run(self.runtime.refresh_release_metadata(self.registry))
        fetch.assert_awaited_once_with(B, "test")
        self.registry.on_change.assert_not_called()
        self.assertEqual(self.runtime.snapshot(self.registry)["release"], value)

    def test_metadata_failure_stays_unknown_and_a_later_background_retry_can_succeed(self):
        self.write_marker(B)
        value = {"repository": "albazrov/reminder_bot", "sha": B, "branch": "test", "pr": 163, "issues": [162]}
        with patch("bot.release_info.fetch_release", new=AsyncMock(side_effect=[OSError("rate limit"), value])):
            with self.assertRaises(OSError):
                asyncio.run(self.runtime.refresh_release_metadata(self.registry))
            self.assertIsNone(self.runtime.snapshot(self.registry)["release"])
            asyncio.run(self.runtime.refresh_release_metadata(self.registry))
        self.assertEqual(self.runtime.snapshot(self.registry)["release"], value)
        self.registry.on_change.assert_not_called()

    def test_background_backfills_confirmed_history_after_current_revision(self):
        self.write_marker(B)
        self.registry.record_system_update("test", "host", A, "2026-12-15T10:00:00+00:00")
        current = {"repository": "albazrov/reminder_bot", "sha": B, "branch": "test", "pr": 165, "issues": [162]}
        previous = {"repository": "albazrov/reminder_bot", "sha": A, "branch": "test", "pr": 163, "issues": [162]}
        with patch("bot.release_info.fetch_release", new=AsyncMock(side_effect=[current, previous])) as fetch:
            asyncio.run(self.runtime.refresh_release_metadata(self.registry))
            self.assertIsNone(self.runtime.snapshot(self.registry)["history"][0]["release"])
            asyncio.run(self.runtime.refresh_release_metadata(self.registry))
            asyncio.run(self.runtime.refresh_release_metadata(self.registry))
        self.assertEqual(fetch.await_args_list[0].args, (B, "test"))
        self.assertEqual(fetch.await_args_list[1].args, (A, "test"))
        self.assertEqual(fetch.await_count, 2)
        self.assertEqual(self.runtime.snapshot(self.registry)["history"][0]["release"], previous)
        self.registry.on_change.assert_not_called()

    def test_unresolvable_current_revision_does_not_block_history_or_its_own_retry(self):
        self.write_marker(B)
        self.registry.record_system_update("test", "host", A, "2026-12-15T10:00:00+00:00")
        previous = {"repository": "albazrov/reminder_bot", "sha": A, "branch": "test", "pr": 163, "issues": [162]}
        current = {**previous, "sha": B, "pr": 165}
        with patch("bot.release_info.fetch_release", new=AsyncMock(side_effect=[
            ValueError("no matching merged PR"), previous, current,
        ])) as fetch:
            with self.assertRaises(ValueError):
                asyncio.run(self.runtime.refresh_release_metadata(self.registry))
            self.assertIsNone(self.runtime.snapshot(self.registry)["release"])
            asyncio.run(self.runtime.refresh_release_metadata(self.registry))
            self.assertEqual(self.runtime.snapshot(self.registry)["history"][0]["release"], previous)
            asyncio.run(self.runtime.refresh_release_metadata(self.registry))
        self.assertEqual([c.args for c in fetch.await_args_list], [(B, "test"), (A, "test"), (B, "test")])
        self.assertEqual(self.runtime.snapshot(self.registry)["release"], current)
        self.assertLessEqual(len(self.runtime._release_attempts), 2)
        self.registry.on_change.assert_not_called()

    def test_only_confirmed_matching_install_is_recorded_once(self):
        self.write_marker(A)
        self.assertFalse(self.runtime.record_confirmed_install(self.registry))
        self.assertEqual(self.registry.list_system_updates("test", "host"), [])
        self.write_marker(B)
        self.assertTrue(self.runtime.record_confirmed_install(self.registry))
        self.assertTrue(self.runtime.record_confirmed_install(self.registry))
        history = self.registry.list_system_updates("test", "host")
        self.assertEqual(history, [{"sha": B, "installed_at": "2026-12-16T10:01:00+00:00"}])
        self.registry.on_change.assert_not_called()

    def test_active_process_version_does_not_change_with_marker(self):
        self.write_marker(B)
        self.runtime.record_confirmed_install(self.registry)
        self.write_marker(C, "2026-12-16T12:30:00+00:00")
        for sha, number, issues in ((B, 163, [162]), (C, 165, [164])):
            self.registry.store_release_metadata({
                "repository": "albazrov/reminder_bot", "sha": sha, "branch": "test", "pr": number, "issues": issues,
            })
        data = self.runtime.snapshot(self.registry)
        self.assertEqual(data["build_sha"], B)
        self.assertEqual(data["installed_sha"], C)
        self.assertEqual(data["history"][0]["sha"], B)
        text = plain_text(render_system_info(data, ZoneInfo("Europe/Moscow")))
        self.assertIn("Релиз: PR #163", text)
        self.assertIn("Установленный релиз: PR #165", text)
        self.assertNotIn(B, text)
        self.assertNotIn(C, text)
        self.assertIn("отличается", text)
        self.assertIn("Установленная сборка: 16.12.2026 15:30:00", text)

    def test_missing_invalid_large_and_symlink_markers_are_unknown(self):
        self.assertEqual(read_install_marker(self.marker), (None, None))
        self.marker.write_text("not a commit")
        self.assertEqual(read_install_marker(self.marker), (None, None))
        self.marker.write_text("a" * 4096)
        self.assertEqual(read_install_marker(self.marker), (None, None))
        self.marker.unlink()
        target = self.root / "target"
        target.write_text(A)
        self.marker.symlink_to(target)
        self.assertEqual(read_install_marker(self.marker), (None, None))

    def test_unknown_build_never_claims_an_install(self):
        self.runtime.build_sha = None
        self.write_marker(B)
        self.assertFalse(self.runtime.record_confirmed_install(self.registry))
        self.assertEqual(self.runtime.snapshot(self.registry)["history"], [])
        text = plain_text(render_system_info(self.runtime.snapshot(self.registry), ZoneInfo("Europe/Berlin")))
        self.assertIn("Релиз: нет данных", text)
        self.assertNotIn(B, text)
        self.assertIn("Сравнение версий недоступно", text)
        self.assertNotIn("отличается", text)
        self.assertIn("Установленная сборка: 16.12.2026 11:01:00", text)

    def test_installed_date_uses_marker_and_requested_timezone(self):
        self.write_marker(B)
        text = plain_text(render_system_info(self.runtime.snapshot(self.registry), ZoneInfo("Europe/Moscow")))
        self.assertIn("Сборка установлена: 16.12.2026 13:01:00", text)
        self.assertIn("Бот запущен: 16.12.2026 13:00:00", text)
        self.assertIn("Часовой пояс: Europe/Moscow", text)

    def test_history_is_persistent_scoped_and_bounded(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for index in range(55):
            self.registry.record_system_update("test", "host", f"{index:040x}",
                                               (start + timedelta(days=index)).isoformat())
        self.registry.record_system_update("prod", "host", A, start.isoformat())
        self.registry.record_system_update("test", "other-host", C, start.isoformat())
        self.registry.initialize(1001, -10001)
        entries = self.registry.list_system_updates("test", "host", limit=50)
        self.assertEqual(len(entries), 50)
        self.assertEqual(entries[0]["sha"], f"{54:040x}")
        self.assertEqual(entries[-1]["sha"], f"{5:040x}")
        self.assertEqual(len(self.registry.list_system_updates("test", "host")), 5)

    def test_same_revision_reinstalled_at_a_new_time_is_a_distinct_event(self):
        self.registry.record_system_update("test", "host", A, "2026-12-15T10:00:00+00:00")
        self.registry.record_system_update("test", "host", B, "2026-12-16T10:00:00+00:00")
        self.registry.record_system_update("test", "host", A, "2026-12-16T11:00:00+00:00")
        history = self.registry.list_system_updates("test", "host")
        self.assertEqual([row["sha"] for row in history], [A, B, A])

    def test_corrupt_or_unavailable_history_does_not_break_snapshot(self):
        self.write_marker(B)
        with patch.object(self.registry, "record_system_update", side_effect=OSError):
            self.assertFalse(self.runtime.record_confirmed_install(self.registry))
        with patch.object(self.registry, "list_system_updates", side_effect=OSError):
            data = self.runtime.snapshot(self.registry)
        self.assertEqual(data["build_sha"], B)
        self.assertIsNone(data["history"])
        text = plain_text(render_system_info(data, ZoneInfo("Europe/Moscow")))
        self.assertIn("Нет данных.", text)
        self.assertNotIn("Нет сохранённых сведений", text)

    def test_metadata_failure_keeps_installation_dates(self):
        self.registry.record_system_update("test", "host", A, "2026-12-15T10:00:00+00:00")
        self.registry.record_system_update("test", "host", B, "2026-12-16T10:01:00+00:00")
        with patch.object(self.registry, "release_metadata", side_effect=OSError):
            data = self.runtime.snapshot(self.registry)
        self.assertEqual([row["sha"] for row in data["history"]], [B, A])
        text = plain_text(render_system_info(data, ZoneInfo("Europe/Moscow")))
        self.assertIn("16.12.2026 13:01:00 · нет данных", text)
        self.assertIn("15.12.2026 13:00:00 · нет данных", text)
        self.assertNotIn("Нет данных.", text)

    def test_invalid_stored_history_sha_is_unknown_without_breaking_screen(self):
        with self.registry._connection(notify=False) as db:
            db.execute("INSERT INTO system_release_history VALUES (?, ?, ?, ?, ?)",
                       ("test", "host", "garbage", "2026-12-16T10:01:00+00:00", "2026-12-16T10:02:00+00:00"))
        history = self.registry.list_system_updates("test", "host")
        self.assertIsNone(history[0]["sha"])
        text = plain_text(render_system_info(self.runtime.snapshot(self.registry), ZoneInfo("Europe/Moscow")))
        self.assertIn("16.12.2026 13:01:00 · нет данных", text)
        self.assertNotIn("garbage", text)
        for invalid in (None, 42, "a" * 12, "g" * 40):
            with self.subTest(invalid=invalid):
                data = self.runtime.snapshot(None)
                data["history"] = [{"sha": invalid, "installed_at": "2026-12-16T10:01:00+00:00"}]
                self.assertIn("13:01:00 · нет данных", plain_text(render_system_info(data, ZoneInfo("Europe/Moscow"))))

    def test_reading_diagnostics_does_not_write_history(self):
        self.write_marker(B)
        with patch.object(self.registry, "record_system_update", side_effect=AssertionError("read-only")) as write:
            data = self.runtime.snapshot(self.registry)
        write.assert_not_called()
        self.assertEqual(data["installed_sha"], B)
        self.assertEqual(data["history"], [])

    def test_archive_sha_does_not_require_git(self):
        with patch("bot.system_info.subprocess.run", side_effect=AssertionError("no git needed")):
            self.assertEqual(active_build(self.root, B, "2026-12-16T10:00:00Z"),
                             (B, "2026-12-16T10:00:00Z"))

    def test_archive_metadata_ignores_cached_bytecode_and_is_captured_once(self):
        metadata = self.root / "bot" / "build_version.py"
        metadata.parent.mkdir()
        metadata.write_text(f'COMMIT_SHA = "{A}"\nCOMMIT_TIME = "2026-12-16T10:00:00Z"\n')
        stamp = metadata.stat().st_mtime
        with patch("bot.system_info.subprocess.run", side_effect=AssertionError("no git needed")):
            runtime = SystemInfo.create(self.root, environment="test")
            metadata.write_text(f'COMMIT_SHA = "{B}"\nCOMMIT_TIME = "2026-12-16T10:00:00Z"\n')
            os.utime(metadata, (stamp, stamp))
            self.assertEqual(active_build(self.root)[0], B)
            self.assertEqual(runtime.build_sha, A)

    def test_archive_metadata_never_executes_code_or_follows_symlinks(self):
        metadata = self.root / "bot" / "build_version.py"
        metadata.parent.mkdir()
        target = self.root / "payload"
        metadata.write_text(f'COMMIT_SHA = __import__("pathlib").Path({str(target)!r}).touch()')
        with patch("bot.system_info.subprocess.run", side_effect=OSError):
            self.assertEqual(active_build(self.root), (None, None))
            self.assertFalse(target.exists())
            metadata.unlink()
            target.write_text(f'COMMIT_SHA = "{A}"')
            metadata.symlink_to(target)
            self.assertEqual(active_build(self.root), (None, None))

    def test_development_lookup_does_not_accept_parent_repository(self):
        result = Mock(stdout=f"{self.root.parent}\n{B}\n")
        with patch("bot.system_info.subprocess.run", return_value=result):
            self.assertEqual(active_build(self.root, "$Format:%H$"), (None, None))

    def test_environment_marker_paths_and_missing_hostname(self):
        with patch("bot.system_info.active_build", return_value=(B, None)), \
                patch("bot.system_info.socket.gethostname", side_effect=OSError):
            test = SystemInfo.create(self.root / "test", environment="test")
            prod = SystemInfo.create(self.root / "prod", environment="prod")
            dev = SystemInfo.create(self.root / "checkout", environment="arbitrary")
        self.assertEqual(test.marker, self.root / ".test-deploy" / "installed")
        self.assertEqual(prod.marker, self.root / "release" / "installed")
        self.assertIsNone(dev.marker)
        self.assertEqual(dev.environment, "dev")

    def test_release_archive_embeds_its_own_exact_commit(self):
        project = Path(__file__).resolve().parents[1]
        repo = self.root / "archive-repo"
        (repo / "bot").mkdir(parents=True)
        (repo / ".gitattributes").write_bytes((project / ".gitattributes").read_bytes())
        (repo / "bot/build_version.py").write_bytes((project / "bot/build_version.py").read_bytes())
        def git(*args):
            return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "-C", str(repo), *args], stderr=subprocess.PIPE, timeout=10)
        git("init", "-q")
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
        expected = git("rev-parse", "HEAD").decode().strip()
        with tarfile.open(fileobj=io.BytesIO(git("archive", "HEAD", "bot/build_version.py"))) as archive:
            contents = archive.extractfile("bot/build_version.py").read().decode()
        assignments = {node.targets[0].id: ast.literal_eval(node.value)
                       for node in ast.parse(contents).body if isinstance(node, ast.Assign)}
        self.assertEqual(assignments["COMMIT_SHA"], expected)
        self.assertNotIn("$Format:", contents)
        self.assertEqual(active_build(repo, "$Format:%H$")[0], expected)
        (repo / "notes").write_text("later commit\n")
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "later")
        self.assertNotEqual(git("rev-parse", "HEAD").decode().strip(), expected)
        with tarfile.open(fileobj=io.BytesIO(git("archive", expected, "bot/build_version.py"))) as archive:
            older = archive.extractfile("bot/build_version.py").read().decode()
        self.assertIn(expected, older)
        (repo / "uncommitted.py").write_text("# local change\n")
        self.assertEqual(active_build(repo, "$Format:%H$"), (None, None))
        self.assertEqual(active_build(self.root, assignments["COMMIT_SHA"], assignments["COMMIT_TIME"])[0], expected)

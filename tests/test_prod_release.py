import fcntl
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import refresh_prod_debian as deploy
from scripts import test_release


class ProdReleaseTest(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.branch = {"protected": True, "commit": {"sha": self.sha}}
        self.run = {
            "id": 13, "run_attempt": 2, "head_sha": self.sha, "head_branch": "main",
            "event": "push", "path": test_release.WORKFLOW,
            "head_repository": {"full_name": test_release.REPOSITORY},
            "status": "in_progress", "conclusion": None,
        }
        self.jobs = {"jobs": [
            {"name": test_release.TEST_CHECK, "status": "completed", "conclusion": "success"},
            {"name": "Развертывание prod", "status": "in_progress", "conclusion": None},
        ]}
        self.rules = [{"type": "pull_request"}, {
            "type": "required_status_checks",
            "parameters": {"required_status_checks": [{"context": test_release.TEST_CHECK}]},
        }]

    def test_only_backup_passes_export_lock_to_child(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "prod").mkdir()
            (root / "prod/manage.sh").write_text(
                'set -eu\n[[ "$1" == backup-data ]]\n'
                'python3 -c \'import os, fcntl; fd = int(os.environ["REMINDER_BOT_EXPORT_FD"]); '
                'fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\'\n'
            )
            path = root / "export.lock"
            with path.open("wb") as owner, path.open("rb") as other, \
                    patch.object(deploy, "ROOT", root), patch.object(deploy, "as_bot", deploy.run):
                fcntl.flock(owner, fcntl.LOCK_EX)
                deploy.deployment_backup(owner.fileno())
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)

    def test_running_main_workflow_needs_successful_tests_and_active_deploy_job(self):
        for conclusion, deploy_status, expected in (
            ("success", "in_progress", self.sha), ("failure", "in_progress", None),
            ("success", "queued", None),
        ):
            with self.subTest(conclusion=conclusion, status=deploy_status):
                self.jobs["jobs"][0]["conclusion"] = conclusion
                self.jobs["jobs"][1]["status"] = deploy_status
                answers = [self.branch, {"workflow_runs": [self.run]}, self.jobs, self.rules, self.branch]
                with patch.object(test_release, "request", side_effect=answers):
                    self.assertEqual(test_release.approved_sha("main"), expected)

    def test_current_sha_checks_running_bot_without_stopping_or_preparing(self):
        with tempfile.TemporaryDirectory() as directory:
            release = Path(directory)
            (release / "installed").write_text(self.sha)
            with patch.object(deploy, "RELEASE", release), patch.object(deploy, "STAGING", release), \
                 patch.object(deploy, "verified_process") as health, patch.object(deploy, "ensure_ci") as ci, \
                 patch.object(deploy, "job") as job:
                deploy.install(self.sha, 12)
                ci.assert_called_once_with(self.sha)
                health.assert_called_once()
                job.assert_not_called()

    def test_timeout_before_mutation_restores_old_marker_and_restarts_old_service(self):
        with tempfile.TemporaryDirectory() as directory:
            release = Path(directory)
            (release / "deploy-intent").write_text(self.sha)
            (release / "previous-installed").write_text("b" * 40)
            with patch.object(deploy, "RELEASE", release), patch.object(deploy, "STAGING", release), \
                 patch.object(deploy, "run") as run, patch.object(deploy, "wait_for_bot"):
                deploy.recover(self.sha)
            run.assert_called_once_with("systemctl", "start", deploy.UNIT)
            self.assertEqual((release / "installed").read_text(), "b" * 40)
            self.assertFalse((release / "deploy-intent").exists())

    def test_new_install_with_existing_intent_never_waits_for_export(self):
        with tempfile.TemporaryDirectory() as directory:
            release = Path(directory)
            (release / "deploy-intent").write_text("b" * 40)
            with patch.object(deploy, "RELEASE", release), patch.object(deploy, "as_bot") as touch, \
                 patch.object(deploy.sys, "argv", ["deploy", self.sha]), patch.object(os, "umask"):
                with self.assertRaisesRegex(RuntimeError, "восстановление"):
                    deploy.main()
                touch.assert_not_called()

    def test_recovery_holds_export_lock_through_start_and_health_check(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "state").mkdir()
            lock = root / "state/export.lock"
            lock.touch()
            (root / "deploy-intent").write_text(self.sha)
            (root / "installed").write_text("b" * 40)

            def assert_locked(*args):
                with lock.open("rb") as stream, self.assertRaises(BlockingIOError):
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

            with patch.object(deploy, "ROOT", root), patch.object(deploy, "RELEASE", root), \
                 patch.object(deploy, "STAGING", root), patch.object(deploy, "as_bot"), \
                 patch.object(deploy.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=os.getuid())), \
                 patch.object(deploy.sys, "argv", ["deploy", "--recover", self.sha]), patch.object(os, "umask"), \
                 patch.object(deploy, "run", side_effect=assert_locked) as start, \
                 patch.object(deploy, "wait_for_bot", side_effect=assert_locked) as health:
                deploy.main()
                start.assert_called_once_with("systemctl", "start", deploy.UNIT)
                health.assert_called_once()
            with lock.open("rb") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_matching_installed_sha_restarts_before_verification_and_keeps_failed_intent(self):
        with tempfile.TemporaryDirectory() as directory:
            release = Path(directory)
            intent = release / "deploy-intent"
            intent.write_text(self.sha)
            (release / "installed").write_text(self.sha)
            running = False

            def start(*args):
                nonlocal running
                self.assertEqual(args, ("systemctl", "start", deploy.UNIT))
                running = True

            def check():
                self.assertTrue(running)
                raise RuntimeError("unhealthy")

            with patch.object(deploy, "RELEASE", release), patch.object(deploy, "STAGING", release), \
                 patch.object(deploy, "run", side_effect=start), patch.object(deploy, "wait_for_bot", side_effect=check):
                with self.assertRaisesRegex(RuntimeError, "unhealthy"):
                    deploy.recover(self.sha)
            self.assertEqual(intent.read_text(), self.sha)

    def test_failed_install_keeps_pending_rollback_reference(self):
        with tempfile.TemporaryDirectory() as directory:
            release = Path(directory)
            (release / "deploy-intent").write_text(self.sha)
            pending = release / "pending"
            pending.write_text(self.sha + "\nrollback.abcd\n")
            with patch.object(deploy, "RELEASE", release), patch.object(deploy, "STAGING", release), \
                 patch.object(deploy, "run") as run:
                deploy.recover(self.sha)
            self.assertTrue((release / "blocked").exists())
            self.assertIn("rollback.abcd", pending.read_text())
            run.assert_called_once_with("systemctl", "stop", deploy.UNIT)

    def test_marker_failure_occurs_before_clearing_recovery_journal(self):
        with tempfile.TemporaryDirectory() as directory:
            release = Path(directory)
            (release / "installed").write_text("b" * 40)
            calls = []
            def job(mode, *args, **kwargs):
                calls.append(mode)
                if mode == "install":
                    (release / "pending").write_text(self.sha + "\nrollback.abcd\n")
                if mode == "confirm":
                    # Simulate the final marker becoming unwritable.
                    (release / ".installed.tmp").mkdir()
                return subprocess.CompletedProcess([], 0, stdout=self.sha)

            with patch.object(deploy, "RELEASE", release), patch.object(deploy, "STAGING", release), \
                 patch.object(deploy, "ensure_ci"), patch.object(deploy, "as_bot"), \
                 patch.object(deploy, "run"), patch.object(os, "chown"), patch.object(deploy.pwd, "getpwnam"), \
                 patch.object(deploy, "verified_process", return_value="42"), \
                 patch.object(deploy, "wait_for_bot", return_value="42"), patch.object(deploy.time, "sleep"), \
                 patch.object(deploy, "job", side_effect=job):
                with self.assertRaises(IsADirectoryError):
                    deploy.install(self.sha, 12)
                deploy.recover(self.sha)
            self.assertNotIn("finish", calls)
            self.assertTrue((release / "blocked").exists())
            self.assertIn("rollback.abcd", (release / "pending").read_text())

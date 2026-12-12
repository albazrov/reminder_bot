import os
import subprocess
import tempfile
import unittest
from pathlib import Path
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
                deploy.install(self.sha)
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
                    deploy.install(self.sha)
                deploy.recover(self.sha)
            self.assertNotIn("finish", calls)
            self.assertTrue((release / "blocked").exists())
            self.assertIn("rollback.abcd", (release / "pending").read_text())

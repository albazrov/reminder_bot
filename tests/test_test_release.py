import unittest
from unittest.mock import patch

from scripts import test_release


class ApprovedTestReleaseTest(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.branch = {"protected": True, "commit": {"sha": self.sha}}
        self.run = {
            "id": 13,
            "run_attempt": 2,
            "head_sha": self.sha,
            "head_branch": "test",
            "event": "push",
            "path": test_release.WORKFLOW,
            "head_repository": {"full_name": test_release.REPOSITORY},
            "status": "completed",
            "conclusion": "success",
        }
        self.jobs = {"jobs": [{"name": "Модульные тесты", "conclusion": "success"}]}
        self.rules = [
            {"type": "pull_request"},
            {"type": "required_status_checks", "parameters": {"required_status_checks": [
                {"context": "Модульные тесты"},
            ]}},
        ]

    def test_accepts_successful_push_and_passed_ci_job(self):
        with patch.object(test_release, "request", side_effect=[
            self.branch, {"workflow_runs": [self.run]}, self.jobs, self.rules, self.branch
        ]) as request:
            self.assertEqual(test_release.approved_sha(), self.sha)
        self.assertIn(f"head_sha={self.sha}", request.call_args_list[1].args[0])
        self.assertEqual(request.call_args_list[2].args[0], "actions/runs/13/attempts/2/jobs")

    def test_requires_pr_and_module_test_rules(self):
        for rules in (self.rules[:1], self.rules[1:]):
            with self.subTest(rules=rules), patch.object(test_release, "request", side_effect=[
                self.branch, {"workflow_runs": [self.run]}, self.jobs, rules,
            ]), self.assertRaises(RuntimeError):
                test_release.approved_sha()

    def test_branch_change_while_verifying_ci_is_not_approved(self):
        next_branch = {"protected": True, "commit": {"sha": "b" * 40}}
        with patch.object(test_release, "request", side_effect=[
            self.branch, {"workflow_runs": [self.run]}, self.jobs, self.rules, next_branch,
        ]):
            self.assertIsNone(test_release.approved_sha())

    def test_rejects_unprotected_branch_and_pull_request_run(self):
        self.branch["protected"] = False
        with patch.object(test_release, "request", return_value=self.branch):
            with self.assertRaises(RuntimeError):
                test_release.approved_sha()

        self.branch["protected"] = True
        self.run["event"] = "pull_request"
        with patch.object(test_release, "request", side_effect=[
            self.branch, {"workflow_runs": [self.run]}
        ]):
            with self.assertRaises(RuntimeError):
                test_release.approved_sha()

    def test_waits_for_current_commit_and_requires_tests_to_run(self):
        self.jobs["jobs"][0]["conclusion"] = "skipped"
        for responses in (
            [self.branch, {"workflow_runs": []}],
            [self.branch, {"workflow_runs": [self.run]}, self.jobs],
        ):
            with self.subTest(responses=responses):
                with patch.object(test_release, "request", side_effect=responses):
                    self.assertIsNone(test_release.approved_sha())

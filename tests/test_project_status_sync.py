import unittest
from subprocess import CompletedProcess
from unittest.mock import patch

from scripts import sync_project_status as sync


class ProjectStatusSyncTests(unittest.TestCase):
    @patch.object(sync, "gh")
    def test_discovery_finds_old_pulls_and_prefers_newest_per_base(self, gh):
        def pull(number, issue):
            return {
                "number": number,
                "headRepositoryOwner": {"login": sync.OWNER},
                "headRepository": {"name": "reminder_bot"},
                "body": f"Связанные задачи: #{issue}",
            }

        def page(*pulls):
            return {"data": {"repository": {"pullRequests": {"nodes": pulls}}}}

        gh.side_effect = [
            [page(pull(122, 120)), page(pull(40, 74), pull(28, 120))],
            [page(pull(55, 74))],
        ]
        self.assertEqual(sync.discover_linked_pulls(), {
            (120, "test"): 122, (74, "test"): 40, (74, "main"): 55,
        })
        self.assertEqual([call.args[-1] for call in gh.call_args_list], ["base=test", "base=main"])
        self.assertTrue(all("--paginate" in call.args for call in gh.call_args_list))

    def test_project_pull_link_round_trips_and_accepts_old_urls(self):
        self.assertEqual(
            sync.project_pull_link(122),
            '<a href="https://github.com/albazrov/reminder_bot/pull/122">#122</a>',
        )
        self.assertEqual(sync.link_number(sync.project_pull_link(122), "pull"), 122)
        self.assertEqual(sync.link_number(f"{sync.REPO_URL}/pull/122", "pull"), 122)
        self.assertIsNone(sync.link_number(sync.project_pull_link(122).replace(">#122", ">#123"), "pull"))
        self.assertEqual(
            sync.link_number(f"{sync.REPO_URL}/actions/runs/47367898949", "actions/runs"),
            47367898949,
        )

    def test_release_links_only_explicit_same_repository_issues(self):
        pr = {
            "headRepositoryOwner": {"login": sync.OWNER},
            "headRepository": {"name": "reminder_bot"},
            "body": "See #5 and #6\n\nСвязанные задачи: #74, #95\n",
        }
        self.assertEqual(sync.linked_issues(pr), {74, 95})
        pr["headRepositoryOwner"] = {"login": "fork-owner"}
        self.assertEqual(sync.linked_issues(pr), set())

    def test_successful_check_is_not_a_clean_review(self):
        pr = {"headRefOid": "current"}
        previous = {
            "id": 1, "user": {"login": sync.BOT}, "commit_id": "previous",
            "state": "COMMENTED", "body": "No actionable comments.",
        }
        self.assertEqual(sync.review_result(pr, [previous], []), "Не сверено")
        review = dict(previous, commit_id="current")
        self.assertEqual(sync.review_result(pr, [review], []), "Без замечаний")
        review["body"] = "## Actionable comments\n\nOne finding outside the diff."
        self.assertEqual(sync.review_result(pr, [review], []), "Есть замечания")

    def test_old_inline_findings_do_not_belong_to_current_review(self):
        pr = {"headRefOid": "current"}
        review = {
            "id": 2, "user": {"login": sync.BOT}, "commit_id": "current",
            "state": "COMMENTED", "body": "No actionable comments.",
        }
        comment = {"pull_request_review_id": 1, "user": {"login": sync.BOT}}
        self.assertEqual(sync.review_result(pr, [review], [comment]), "Без замечаний")
        comment["pull_request_review_id"] = 2
        self.assertEqual(sync.review_result(pr, [review], [comment]), "Есть замечания")

    @patch.object(sync, "repository_api", return_value=[])
    @patch.object(sync, "get_pull")
    def test_skipped_automatic_review_awaits_manual_start(self, get_pull, api):
        get_pull.return_value = {
            "headRefOid": "current", "state": "OPEN", "isDraft": False,
            "statusCheckRollup": [{"name": "CodeRabbit", "status": "COMPLETED", "conclusion": "SKIPPED"}],
        }
        self.addCleanup(sync.review_status.cache_clear)
        self.assertEqual(sync.review_status(115), "Ожидает запуска")

    @patch.object(sync, "repository_api")
    @patch.object(sync, "get_pull")
    def test_clean_bot_summary_can_be_the_only_review_report(self, get_pull, api):
        get_pull.return_value = {
            "headRefOid": "current", "state": "OPEN", "isDraft": False,
            "statusCheckRollup": [{"name": "CodeRabbit", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        }
        bot_summary = {
            "user": {"login": sync.BOT},
            "body": "No actionable comments were generated in the recent review.\n"
                    '<!-- change_assessment_commit:"current" -->',
        }
        api.side_effect = lambda path: [bot_summary] if path.startswith("issues/") else []
        self.addCleanup(sync.review_status.cache_clear)
        self.assertEqual(sync.review_status(113), "Без замечаний")
        self.assertFalse(sync.clean_review_summary({"headRefOid": "next"}, [bot_summary]))

    def test_deploy_step_required_and_skipped_job_ignored(self):
        run = {"status": "completed"}
        job = {"name": sync.DEPLOY_JOB, "status": "completed", "conclusion": "skipped", "steps": []}
        self.assertIsNone(sync.deployment_result(run, [job]))
        job["conclusion"] = "success"
        self.assertIsNone(sync.deployment_result(run, [job]))
        job["steps"] = [{"name": sync.DEPLOY_STEP, "conclusion": "success"}]
        self.assertEqual(sync.deployment_result(run, [job]), "Развёрнут")
        job["conclusion"] = "failure"
        job["steps"][0]["conclusion"] = "failure"
        self.assertEqual(sync.deployment_result(run, [job]), "Ошибка")
        job["name"] = sync.PROD_DEPLOY_JOB
        self.assertEqual(sync.deployment_result(run, [job]), "Ошибка")
        job["conclusion"] = job["steps"][0]["conclusion"] = "success"
        self.assertEqual(sync.deployment_result(run, [job]), "Развёрнут")

    @patch.object(sync, "run_jobs", return_value=[{"name": "Модульные тесты", "conclusion": "success"}])
    @patch.object(sync.subprocess, "run")
    @patch.object(sync, "gh")
    def test_verified_test_requires_both_hosts_on_the_same_sha(self, gh, ssh, jobs):
        sha = "a" * 40
        url = f"{sync.REPO_URL}/actions/runs/50"
        run = {"head_branch": "test", "event": "push", "path": ".github/workflows/deploy.yml",
               "status": "completed", "conclusion": "success", "head_sha": sha, "html_url": url,
               "head_repository": {"full_name": sync.REPOSITORY}}
        gh.side_effect = [run, {"commit": {"sha": sha}}, run]
        installed = CompletedProcess([], 0, stdout=f"{sha}\n")
        ssh.side_effect = [installed, installed, installed, CompletedProcess([], 1, stdout="")]
        self.assertEqual(sync.verified_test_run(50, "pi", "debian"),
                         {"databaseId": 50, "headSha": sha, "url": url})
        self.assertIn('test "$(id -un)" = pi', ssh.call_args_list[0].args[0][-1])
        self.assertIn('test "$(id -un)" = reminderbot', ssh.call_args_list[1].args[0][-1])
        with self.assertRaisesRegex(RuntimeError, "debian"):
            sync.verified_test_run(50, "pi", "debian")
        with self.assertRaisesRegex(RuntimeError, "отдельные"):
            sync.verified_test_run(50, "pi", "pi")

    @patch.object(sync, "saved_deployment", return_value=None)
    @patch.object(sync, "review_status", return_value="Без замечаний")
    @patch.object(sync, "get_pull")
    @patch.object(sync, "environment_runs", return_value=[])
    @patch.object(sync, "discover_linked_pulls", return_value={})
    def test_verified_test_clears_previous_status_before_replacing_run(self, discover, runs, get_pull, review, saved):
        sha = "a" * 40
        get_pull.return_value = {"number": 130, "state": "MERGED", "baseRefName": "test",
                                 "headRefOid": "b" * 40, "mergeCommit": {"oid": sha}}
        evidence = {"databaseId": 51, "headSha": sha, "url": f"{sync.REPO_URL}/actions/runs/51"}
        current = {"PR реализации": sync.project_pull_link(130), "Деплой в test": "Ошибка",
                   "Запуск test": f"{sync.REPO_URL}/actions/runs/50"}
        actual = [(field, value) for _, _, field, value in sync.changes_for([(131, "id", current)], evidence)
                  if field in {"Деплой в test", "Запуск test"}]
        self.assertEqual(actual, [("Деплой в test", "Не сверено"), ("Запуск test", evidence["url"]),
                                  ("Деплой в test", "Развёрнут")])

    @patch.object(sync, "saved_deployment", return_value=None)
    @patch.object(sync, "includes_commit", side_effect=lambda commit, deployed: commit == deployed)
    def test_only_newer_matching_deployment_updates_environment(self, includes_commit, saved):
        pr = {"state": "MERGED", "headRefOid": "source", "mergeCommit": {"oid": "merge"}}
        recorded_url = f"{sync.REPO_URL}/actions/runs/50"
        old = {"databaseId": 49, "headSha": "merge", "url": f"{sync.REPO_URL}/actions/runs/49"}
        wrong = {"databaseId": 52, "headSha": "source", "url": f"{sync.REPO_URL}/actions/runs/52"}
        recent = {"databaseId": 51, "headSha": "merge", "url": f"{sync.REPO_URL}/actions/runs/51"}

        self.assertEqual(sync.deployment_update(pr, [(old, "Ошибка")], recorded_url), {})
        self.assertEqual(sync.deployment_update(pr, [(wrong, "Развёрнут")], recorded_url, production=True), {})
        self.assertEqual(sync.deployment_update(pr, [(recent, "Ошибка")], recorded_url, production=True),
                         {"Деплой в прод": "Ошибка", "Запуск прод": recent["url"]})

    @patch.object(sync, "saved_deployment", return_value=None)
    @patch.object(sync, "includes_commit", return_value=True)
    def test_existing_success_keeps_its_run_when_new_release_inherits_change(self, includes_commit, saved):
        pr = {"state": "MERGED", "headRefOid": "source", "mergeCommit": {"oid": "merge"}}
        newer = {"databaseId": 52, "headSha": "unrelated-release",
                 "url": f"{sync.REPO_URL}/actions/runs/52"}
        self.assertEqual(sync.deployment_update(
            pr, [(newer, "Развёрнут")], f"{sync.REPO_URL}/actions/runs/50", "Развёрнут",
        ), {})
        includes_commit.assert_not_called()

    @patch.object(sync, "includes_commit", side_effect=lambda commit, deployed: (
        commit, deployed
    ) == ("merge", "descendant"))
    def test_descendant_test_deployment_and_partial_write_recovery(self, includes_commit):
        pr = {"state": "MERGED", "headRefOid": "source", "mergeCommit": {"oid": "merge"}}
        descendant = {"databaseId": 51, "headSha": "descendant",
                      "url": f"{sync.REPO_URL}/actions/runs/51"}
        unrelated = {"databaseId": 52, "headSha": "unrelated",
                     "url": f"{sync.REPO_URL}/actions/runs/52"}
        self.assertEqual(sync.deployment_update(
            pr, [(unrelated, "Развёрнут"), (descendant, "Развёрнут")], None,
        ), {"Деплой в test": "Развёрнут", "Запуск test": descendant["url"]})
        self.assertEqual(sync.deployment_update(
            pr, [(descendant, "Ошибка")], descendant["url"], "Развёрнут",
        ), {"Деплой в test": "Ошибка", "Запуск test": descendant["url"]})

    @patch.object(sync, "gh", side_effect=RuntimeError("Run unavailable"))
    def test_unavailable_saved_run_keeps_evidence_and_allows_exact_replacement(self, gh):
        self.addCleanup(sync.saved_deployment.cache_clear)
        pr = {"state": "MERGED", "headRefOid": "source", "mergeCommit": {"oid": "merge"}}
        url = f"{sync.REPO_URL}/actions/runs/50"
        self.assertEqual(sync.deployment_update(pr, [], url, "Развёрнут"), {})
        run = {"databaseId": 51, "headSha": "merge", "url": f"{sync.REPO_URL}/actions/runs/51"}
        self.assertEqual(sync.deployment_update(pr, [(run, "Развёрнут")], url, "Развёрнут"),
                         {"Деплой в test": "Развёрнут", "Запуск test": run["url"]})

    @patch.object(sync, "gh")
    @patch.object(sync, "includes_commit", side_effect=lambda first, second: (first, second) == ("merge", "new"))
    def test_old_saved_failure_repairs_interrupted_deployment_status(self, includes_commit, gh):
        self.addCleanup(sync.saved_deployment.cache_clear)
        url = f"{sync.REPO_URL}/actions/runs/51"
        gh.return_value = {
            "databaseId": 51, "headSha": "new", "status": "completed", "url": url,
            "workflowName": sync.DEPLOY_WORKFLOW, "headBranch": "dev", "event": "pull_request",
            "jobs": [{"name": sync.DEPLOY_JOB, "conclusion": "failure", "steps": []}],
        }
        pr = {"state": "MERGED", "headRefOid": "source", "mergeCommit": {"oid": "merge"}}
        self.assertEqual(sync.deployment_update(pr, [], url, "Развёрнут"),
                         {"Деплой в test": "Ошибка", "Запуск test": url})

    @patch.object(sync, "review_status", return_value="Без замечаний")
    @patch.object(sync, "get_pull")
    @patch.object(sync, "environment_runs")
    @patch.object(sync, "discover_linked_pulls", return_value={(74, "test"): 120, (74, "main"): 125})
    def test_replacement_pr_and_historical_production_run(self, discover, runs, get_pull, review):
        get_pull.side_effect = [
            {"number": 120, "state": "OPEN", "headRefOid": "source", "isDraft": False, "baseRefName": "test"},
            {"number": 125, "state": "MERGED", "baseRefName": "main", "mergeCommit": {"oid": "old"}},
        ]
        historic = {"databaseId": 5, "headSha": "old", "url": f"{sync.REPO_URL}/actions/runs/5"}
        runs.side_effect = [[], [], [(historic, "Развёрнут")]]
        current = {"PR реализации": sync.project_pull_link(100), "Деплой в test": "Развёрнут",
                   "Запуск test": f"{sync.REPO_URL}/actions/runs/50"}
        actual = {field: value for _, _, field, value in sync.changes_for([(74, "id", current)])}
        self.assertEqual(actual["PR реализации"], sync.project_pull_link(120))
        self.assertEqual(actual["Запуск test"], "")
        self.assertEqual(actual["Деплой в test"], "Не сверено")
        self.assertEqual(actual["Деплой в прод"], "Развёрнут")
        self.assertEqual(actual["Запуск прод"], historic["url"])
        runs.assert_called_with("main", "push", "old")

    @patch.object(sync, "review_status", return_value="Не сверено")
    @patch.object(sync, "get_pull")
    @patch.object(sync, "environment_runs", return_value=[])
    @patch.object(sync, "discover_linked_pulls", return_value={(74, "test"): 120, (74, "main"): 125})
    def test_first_association_resets_orphaned_evidence(self, discover, runs, get_pull, review):
        pulls = {
            120: {"number": 120, "state": "MERGED", "baseRefName": "test", "headRefOid": "source"},
            125: {"number": 125, "state": "OPEN", "baseRefName": "main"},
        }
        get_pull.side_effect = pulls.__getitem__
        current = {"Деплой в test": "Развёрнут", "Деплой в прод": "Развёрнут",
                   "Запуск test": f"{sync.REPO_URL}/actions/runs/50",
                   "Запуск прод": f"{sync.REPO_URL}/actions/runs/51",
                   "CodeRabbit": "Без замечаний"}
        actual = {field: value for _, _, field, value in sync.changes_for([(74, "id", current)])}
        self.assertEqual(actual["Запуск test"], "")
        self.assertEqual(actual["Запуск прод"], "")
        self.assertEqual(actual["Деплой в test"], "Не сверено")
        self.assertEqual(actual["Деплой в прод"], "Не сверено")
        self.assertEqual(actual["CodeRabbit"], "Не сверено")

    @patch.object(sync, "environment_runs", return_value=[])
    @patch.object(sync, "get_pull")
    @patch.object(sync, "review_status")
    @patch.object(sync, "discover_linked_pulls")
    def test_interrupted_replacement_never_attaches_review_to_old_pr(self, discover, review, get_pull, runs):
        get_pull.side_effect = lambda number: {
            "number": number, "state": "MERGED", "baseRefName": "test", "headRefOid": "source",
        }
        review.side_effect = lambda number: "Без замечаний" if number == 120 else "Не сверено"
        initial = {"PR реализации": sync.project_pull_link(100), "CodeRabbit": "Есть замечания"}
        discover.return_value = {(74, "test"): 120}
        changes = list(sync.changes_for([(74, "id", initial)]))
        review_changes = [(field, value) for _, _, field, value in changes
                          if field in {"CodeRabbit", "PR реализации"}]
        self.assertEqual(review_changes, [
            ("CodeRabbit", "Не сверено"),
            ("PR реализации", sync.project_pull_link(120)),
            ("CodeRabbit", "Без замечаний"),
        ])
        discover.return_value = {(74, "test"): 100}
        relevant = {"PR реализации", "CodeRabbit"}
        for count in range(len(changes) + 1):
            with self.subTest(writes=count):
                current = {**initial, **{field: value for _, _, field, value in changes[:count]}}
                for _, _, field, value in sync.changes_for([(74, "id", current)]):
                    if field in relevant:
                        current[field] = value
                self.assertEqual(current["PR реализации"], sync.project_pull_link(100))
                self.assertNotEqual(current["CodeRabbit"], "Без замечаний")

    @patch.object(sync, "saved_deployment", return_value=None)
    @patch.object(sync, "get_pull")
    @patch.object(sync, "environment_runs", return_value=[])
    @patch.object(sync, "discover_linked_pulls", return_value={(74, "main"): 125})
    def test_retargeted_release_is_rejected_and_old_link_is_checked(self, discover, runs, get_pull, saved):
        get_pull.side_effect = lambda number: {
            "number": number, "state": "OPEN", "baseRefName": "test" if number == 125 else "main",
        }
        for stored, expected in ((100, {}), (125, {
            "PR в main": "", "Деплой в прод": "Не запускался", "Запуск прод": "",
        })):
            with self.subTest(stored=stored):
                current = {"PR в main": sync.project_pull_link(stored), "Деплой в прод": "Развёрнут",
                           "Запуск прод": f"{sync.REPO_URL}/actions/runs/50"}
                actual = {field: value for _, _, field, value in sync.changes_for([(74, "id", current)])
                          if field in current}
                self.assertEqual(actual, expected)

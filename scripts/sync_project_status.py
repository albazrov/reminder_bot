"""Synchronize the existing issue rows in the reminder_bot release project."""

import argparse
import json
import os
import re
import subprocess
from functools import lru_cache


OWNER = "albazrov"
REPOSITORY = f"{OWNER}/reminder_bot"
PROJECT_NUMBER = 3
REPO_URL = f"https://github.com/{REPOSITORY}"
PULL_FIELDS = "number,url,state,isDraft,baseRefName,headRefOid,mergeCommit,headRepositoryOwner,headRepository,body,statusCheckRollup"
DEPLOY_JOB = "Развертывание тестовой или рабочей версии"
PROD_DEPLOY_JOB = "Развертывание prod"
DEPLOY_STEP = "Развертывание и запуск бота"
DEPLOY_WORKFLOW = "CI/CD бота-напоминателя"
BOT = "coderabbitai[bot]"
SHA = re.compile(r"[0-9a-f]{40}")
ISSUE_LINE = re.compile(r"^Связанные задачи\s*:\s*(#[0-9]+(?:\s*,\s*#[0-9]+)*)\s*$", re.MULTILINE)

DISCOVERY_QUERY = """
query($owner: String!, $name: String!, $base: String!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 100, after: $endCursor, baseRefName: $base, states: [OPEN, MERGED]) {
      pageInfo { endCursor hasNextPage }
      nodes {
        number
        headRepositoryOwner { login }
        headRepository { name }
        body
      }
    }
  }
}
"""

PROJECT_QUERY = """
query($owner: String!, $number: Int!, $after: String) {
  user(login: $owner) {
    projectV2(number: $number) {
      id title
      fields(first: 50) {
        nodes {
          ... on ProjectV2Field { id name }
          ... on ProjectV2SingleSelectField { id name options { id name } }
        }
      }
      items(first: 50, after: $after) {
        pageInfo { endCursor hasNextPage }
        nodes {
          id
          content { ... on Issue { number repository { nameWithOwner } } }
          fieldValues(first: 30) {
            nodes {
              ... on ProjectV2ItemFieldTextValue {
                text field { ... on ProjectV2FieldCommon { name } }
              }
              ... on ProjectV2ItemFieldSingleSelectValue {
                name field { ... on ProjectV2FieldCommon { name } }
              }
            }
          }
        }
      }
    }
  }
}
"""

UPDATE = """
mutation($input: UpdateProjectV2ItemFieldValueInput!) {
  updateProjectV2ItemFieldValue(input: $input) { projectV2Item { id } }
}
"""


def gh(*arguments, project=False, payload=None):
    env = os.environ.copy()
    token = env.pop("PROJECT_SYNC_TOKEN", "")
    if project and token:
        env["GH_TOKEN"] = token
    result = subprocess.run(
        ["gh", *arguments],
        input=json.dumps(payload) if payload is not None else "",
        capture_output=True, text=True, env=env, timeout=60, check=False,
    )
    if result.returncode:
        # GitHub's error output is not printed because it can contain request data.
        raise RuntimeError(f"GitHub CLI failed ({result.returncode}): {' '.join(arguments)}")
    return json.loads(result.stdout)


def project_query(query, **variables):
    response = gh("api", "graphql", "--input", "-", project=True, payload={
        "query": query, "variables": variables,
    })
    if response.get("errors"):
        raise RuntimeError("GitHub Project returned a GraphQL error")
    return response["data"]


def get_project():
    cursor = None
    rows = []
    while True:
        project = project_query(
            PROJECT_QUERY, owner=OWNER, number=PROJECT_NUMBER, after=cursor,
        )["user"]["projectV2"]
        if not project:
            raise RuntimeError(f"Cannot access personal GitHub Project #{PROJECT_NUMBER}")
        items = project["items"]
        for item in items["nodes"]:
            issue = item["content"] or {}
            if issue.get("repository", {}).get("nameWithOwner") != REPOSITORY:
                continue
            fields = {
                node["field"]["name"]: node.get("text", node.get("name"))
                for node in item["fieldValues"]["nodes"] if node and node.get("field")
            }
            rows.append((issue["number"], item["id"], fields))
        if not items["pageInfo"]["hasNextPage"]:
            return project, rows
        cursor = items["pageInfo"]["endCursor"]


def linked_issues(pr):
    if (pr.get("headRepositoryOwner") or {}).get("login") != OWNER:
        return set()
    if (pr.get("headRepository") or {}).get("name") != "reminder_bot":
        return set()
    return {
        int(number)
        for group in ISSUE_LINE.findall(pr["body"] or "")
        for number in re.findall(r"[0-9]+", group)
    }


def repository_api(path):
    pages = gh("api", f"repos/{REPOSITORY}/{path}", "--paginate", "--slurp")
    return [entry for page in pages for entry in page]


def link_number(value, path):
    match = re.fullmatch(rf"{re.escape(REPO_URL)}/{path}/([0-9]+)", value or "")
    if match:
        return int(match[1])
    if path == "pull":
        match = re.fullmatch(
            rf'<a href="{re.escape(REPO_URL)}/pull/([0-9]+)">#\1</a>', value or "",
        )
        if match:
            return int(match[1])
    return None


def project_pull_link(number):
    return f'<a href="{REPO_URL}/pull/{number}">#{number}</a>'


def pull_status(implementation, release):
    if release and release["state"] == "MERGED" and release["baseRefName"] == "main":
        return "Слит в main"
    if not implementation:
        return "Без PR"
    if implementation["state"] == "OPEN":
        return "Черновик" if implementation["isDraft"] else "Открыт"
    if implementation["state"] == "MERGED" and implementation["baseRefName"] == "test":
        return "Слит в test"
    return "Не сверено"


def review_result(pr, reviews, inline):
    sha = pr["headRefOid"]
    current = [review for review in reviews if
               review["user"]["login"] == BOT and review["commit_id"] == sha
               and review["state"] != "DISMISSED"]
    if current:
        latest = current[-1]
        body = latest["body"] or ""
        if any(comment["user"]["login"] == BOT and comment["pull_request_review_id"] == latest["id"]
               for comment in inline):
            return "Есть замечания"
        if re.search(r"^#{1,6}\s+Actionable comments\s*$|Actionable comments posted:\s*[1-9]",
                     body, re.IGNORECASE | re.MULTILINE):
            return "Есть замечания"
        if re.search(r"^\s*>?\s*(?:\*\*)?No actionable comments\b", body,
                     re.IGNORECASE | re.MULTILINE):
            return "Без замечаний"
    return "Не сверено"


def clean_review_summary(pr, comments):
    marker = f'<!-- change_assessment_commit:"{pr["headRefOid"]}" -->'
    return any(
        comment["user"]["login"] == BOT
        and marker in (comment["body"] or "")
        and "No actionable comments were generated in the recent review." in (comment["body"] or "")
        for comment in comments
    )


@lru_cache(maxsize=None)
def get_pull(number):
    return gh("pr", "view", str(number), "--repo", REPOSITORY, "--json", PULL_FIELDS)


@lru_cache(maxsize=None)
def review_status(number):
    pr = get_pull(number)
    checks = [
        check for check in pr["statusCheckRollup"] if check.get("name") == "CodeRabbit"
    ]
    if not checks and pr["isDraft"]:
        return "Ожидает запуска"
    conclusion = None
    if checks:
        check = max(checks, key=lambda entry: (entry.get("startedAt") or "", entry.get("detailsUrl") or ""))
        if check["status"] != "COMPLETED":
            return "В работе"
        conclusion = check["conclusion"]
        if conclusion == "NEUTRAL":
            comments = repository_api(f"issues/{number}/comments?per_page=100")
            latest_bot = next((comment for comment in reversed(comments)
                               if comment["user"]["login"] == BOT), None)
            if latest_bot and re.search(r"rate[ -]limit|limit to reset", latest_bot["body"] or "", re.I):
                return "Ожидает окна"
    if checks or pr["state"] != "OPEN":
        result = review_result(
            pr, repository_api(f"pulls/{number}/reviews?per_page=100"),
            repository_api(f"pulls/{number}/comments?per_page=100"),
        )
        if result == "Не сверено" and conclusion == "SUCCESS" and clean_review_summary(
            pr, repository_api(f"issues/{number}/comments?per_page=100"),
        ):
            return "Без замечаний"
        if result == "Не сверено" and conclusion == "SKIPPED" and pr["state"] == "OPEN":
            return "Ожидает запуска"
        return result
    return "Ожидает запуска"


def deployment_result(run, jobs):
    job = next((job for job in jobs if job["name"] in {DEPLOY_JOB, PROD_DEPLOY_JOB}), None)
    if not job or job["conclusion"] == "skipped":
        return None
    step = next((step for step in job["steps"] if step["name"] == DEPLOY_STEP), None)
    if step and step["conclusion"] == "success":
        return "Развёрнут"
    if job["conclusion"] in {"failure", "timed_out"}:
        return "Ошибка"
    if job["conclusion"] == "cancelled" and job.get("startedAt"):
        return "Не сверено"
    if job["status"] == "in_progress" and run["status"] == "in_progress":
        return "В процессе"
    return None


@lru_cache(maxsize=None)
def run_jobs(run_id):
    return gh("run", "view", str(run_id), "--repo", REPOSITORY, "--json", "jobs")["jobs"]


@lru_cache(maxsize=None)
def environment_runs(branch, event, commit=None):
    commit_filter = ["--commit", commit] if commit else []
    runs = gh(
        "run", "list", "--repo", REPOSITORY, "--workflow", "deploy.yml", "--branch", branch,
        "--event", event, "--limit", "12", "--json", "databaseId,headSha,status,url,createdAt",
        *commit_filter,
    )
    results = []
    for run in sorted(runs, key=lambda entry: (entry["createdAt"], entry["databaseId"]), reverse=True):
        status = deployment_result(run, run_jobs(run["databaseId"]))
        if status:
            results.append((run, status))
    return results


@lru_cache(maxsize=None)
def includes_commit(commit, deployed):
    if not all(SHA.fullmatch(sha or "") for sha in (commit, deployed)):
        return False
    if commit == deployed:
        return True
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", commit, deployed], capture_output=True,
        check=False, timeout=15,
    )
    if result.returncode not in {0, 1}:
        print(f"Не удалось сверить историю {commit} → {deployed}. Обновите checkout.", flush=True)
    return result.returncode == 0


@lru_cache(maxsize=None)
def saved_deployment(run_id, branch, event):
    try:
        run = gh(
            "run", "view", str(run_id), "--repo", REPOSITORY, "--json",
            "databaseId,headSha,status,url,event,headBranch,workflowName,jobs",
        )
    except (RuntimeError, subprocess.TimeoutExpired):
        print(f"Не удалось сверить сохранённый запуск {run_id}", flush=True)
        return None
    if (run["workflowName"], run["headBranch"], run["event"]) != (DEPLOY_WORKFLOW, branch, event):
        return None
    status = deployment_result(run, run["jobs"])
    return (run, status) if status else None


def deployment_update(pr, runs, existing_url, existing_status=None, *, production=False):
    if not pr or (production and pr["state"] != "MERGED"):
        return {}
    commit = pr.get("mergeCommit") or {}
    candidates = [commit.get("oid")]
    if not production:
        candidates.append(pr["headRefOid"])
    previous_id = link_number(existing_url, "actions/runs") or 0
    recorded = next((status for run, status in runs if run["databaseId"] == previous_id), None)
    if previous_id and recorded is None:
        branch, event = ("main", "push") if production else ("dev", "pull_request")
        previous = saved_deployment(previous_id, branch, event)
        if previous is not None:
            runs = [*runs, previous]
            recorded = previous[1]
    # Keep the evidence for an already released change. Subsequent releases
    # that merely inherit its commit do not replace the original run link.
    exact_only = production or (
        pr["state"] == "MERGED" and previous_id and existing_status == "Развёрнут"
        and recorded in {None, "Развёрнут"}
    )
    for run, status in runs:
        if run["databaseId"] < previous_id:
            continue
        sha = run["headSha"]
        matches = sha in candidates if exact_only else any(
            includes_commit(commit, sha) for commit in candidates
        )
        if matches:
            environment = "прод" if production else "test"
            return {f"Деплой в {environment}": status, f"Запуск {environment}": run["url"]}
    return {}


def initial_updates(current, implementation, release, *, same_implementation):
    values = {"Статус PR": pull_status(implementation, release)}
    if implementation:
        values["PR реализации"] = project_pull_link(implementation["number"])
        review = review_status(implementation["number"])
        if (review != "Не сверено" or implementation["state"] == "OPEN"
                or not same_implementation or "CodeRabbit" not in current):
            values["CodeRabbit"] = review
    else:
        values["CodeRabbit"] = "Не применимо"
    if release:
        values["PR в main"] = project_pull_link(release["number"])
    for field, associated_pr in (("Деплой в test", implementation), ("Деплой в прод", release)):
        if not current.get(field):
            values[field] = "Не сверено" if associated_pr else "Не запускался"
    return values


def discover_linked_pulls():
    matches = {}
    for base in ("test", "main"):
        pages = gh(
            "api", "graphql", "--paginate", "--slurp",
            "-f", f"query={DISCOVERY_QUERY}", "-f", f"owner={OWNER}",
            "-f", f"name={REPOSITORY.split('/')[-1]}", "-f", f"base={base}",
        )
        for page in pages:
            for pr in page["data"]["repository"]["pullRequests"]["nodes"]:
                for issue in linked_issues(pr):
                    key = (issue, base)
                    matches[key] = max(matches.get(key, 0), pr["number"])
    return matches


def associated_pull(discovered, stored, base):
    if discovered:
        pull = get_pull(discovered)
        if pull["baseRefName"] == base:
            return pull
    if stored:
        pull = get_pull(stored)
        if pull["baseRefName"] == base or (base == "test" and pull["baseRefName"] == "dev"):
            return pull
    return None


def verified_test_run(run_id, raspberry, debian):
    if raspberry == debian:
        raise RuntimeError("Укажите отдельные SSH-подключения для обоих серверов")
    run = gh(
        "api", f"repos/{REPOSITORY}/actions/runs/{run_id}",
    )
    if (run["head_branch"], run["event"], run["path"], run["status"], run["conclusion"]) != (
        "test", "push", ".github/workflows/deploy.yml", "completed", "success",
    ) or run["head_repository"]["full_name"] != REPOSITORY:
        raise RuntimeError("Запуск не подтверждает релизный CI ветки test")
    sha = run["head_sha"]
    if not SHA.fullmatch(sha) or not any(
        job["name"] == "Модульные тесты" and job["conclusion"] == "success"
        for job in run_jobs(run_id)
    ):
        raise RuntimeError("Для указанного SHA не подтверждены модульные тесты")
    hosts = (
        (raspberry, "pi", "/mnt/external_data/reminder_bot", (
            'cd -- "$root/test" && SHM_DIR=/dev/shm/reminder_bot/test ./manage.sh status >/dev/null'
        )),
        (debian, "reminderbot", "/srv/reminder_bot", "systemctl is-active --quiet reminderbot-test.service"),
    )
    for host, account, root, status in hosts:
        if host.startswith("-") or any(char.isspace() for char in host):
            raise RuntimeError("Некорректный SSH-адрес тестового хоста")
        result = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
             "-o", "ConnectTimeout=10", host,
             f'root={root}; state="$root/.test-deploy"; '
             f'test "$(id -un)" = {account} && test ! -e "$state/pending" && '
             f'{status} && cat "$state/installed" && '
             'test ! -e "$state/pending"'],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if result.returncode or result.stdout.strip() != sha:
            raise RuntimeError(f"На {host} не подтверждён установленный test {sha}")
    if gh("api", f"repos/{REPOSITORY}/branches/test")["commit"]["sha"] != sha:
        raise RuntimeError("Ветка test изменилась во время проверки хостов")
    return {"databaseId": run_id, "headSha": sha, "url": run["html_url"]}


def changes_for(rows, verified_test=None):
    matches = discover_linked_pulls()
    test_runs = environment_runs("dev", "pull_request")
    prod_runs = environment_runs("main", "push")
    for number, item_id, current in rows:
        stored_impl = link_number(current.get("PR реализации"), "pull")
        stored_prod = link_number(current.get("PR в main"), "pull")
        implementation = associated_pull(matches.get((number, "test")), stored_impl, "test")
        release = associated_pull(matches.get((number, "main")), stored_prod, "main")
        impl_number = implementation["number"] if implementation else None
        prod_number = release["number"] if release else None
        values = initial_updates(
            current, implementation, release, same_implementation=stored_impl == impl_number,
        )
        test_url = current.get("Запуск test")
        test_status = current.get("Деплой в test")
        invalidations = {}
        if impl_number != stored_impl:
            test_url = test_status = None
            invalidations.update({
                "CodeRabbit": "Не сверено",
                "Деплой в test": "Не сверено" if implementation else "Не запускался",
                "Запуск test": "",
            })
            if not implementation:
                values["PR реализации"] = ""
        candidates = test_runs
        if verified_test and implementation and implementation["state"] == "MERGED":
            candidates = [(verified_test, "Развёрнут"), *test_runs]
        test_evidence = deployment_update(implementation, candidates, test_url, test_status)
        if (verified_test and test_evidence.get("Запуск test") == verified_test["url"]
                and test_url != verified_test["url"]):
            invalidations.setdefault("Деплой в test", "Не сверено")
        values.update(test_evidence)
        prod_url = current.get("Запуск прод")
        if prod_number != stored_prod:
            prod_url = None
            invalidations.update({
                "Деплой в прод": "Не сверено" if release else "Не запускался", "Запуск прод": "",
            })
            if not release:
                values["PR в main"] = ""
        if release:
            evidence = deployment_update(release, prod_runs, prod_url, production=True)
            merge_sha = (release.get("mergeCommit") or {}).get("oid")
            if not evidence and release["state"] == "MERGED" and merge_sha:
                evidence = deployment_update(
                    release, environment_runs("main", "push", merge_sha), prod_url, production=True,
                )
            values.update(evidence)
        # A stopped sync must leave evidence either with its own PR or unset.
        staged = sorted(values.items(), key=lambda entry: (
            0 if entry[0].startswith("PR ") else 1 if entry[0].startswith("Запуск ") else 2
        ))
        written = dict(current)
        for field, value in [*invalidations.items(), *staged]:
            if written.get(field) != value:
                yield number, item_id, field, value
                written[field] = value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-test", nargs=3, metavar=("RUN_ID", "RASPBERRY_SSH", "DEBIAN_SSH"),
                        help="подтвердить установленный test по SSH и сверить релизный CI")
    args = parser.parse_args()
    dry_run = os.environ.get("DRY_RUN", "true").lower() != "false"
    if os.environ.get("GITHUB_ACTIONS") == "true" and not os.environ.get("PROJECT_SYNC_TOKEN"):
        raise RuntimeError("Set the PROJECT_SYNC_TOKEN repository secret")
    evidence = None
    if args.verify_test:
        run_id, raspberry, debian = args.verify_test
        if not re.fullmatch(r"[1-9][0-9]*", run_id):
            parser.error("--verify-test требует числовой RUN_ID")
        evidence = verified_test_run(int(run_id), raspberry, debian)
    project, rows = get_project()
    print(f"{project['title']} (#{PROJECT_NUMBER}): {len(rows)} issues", flush=True)
    fields = {field["name"]: field for field in project["fields"]["nodes"] if field}
    plans = []
    for number, item_id, name, value in changes_for(rows, verified_test=evidence):
        field = fields[name]
        if "options" in field:
            option = next(option["id"] for option in field["options"] if option["name"] == value)
            field_value = {"singleSelectOptionId": option}
        else:
            field_value = {"text": value}
        print(f"#{number} | {name} | {value}", flush=True)
        plans.append({"projectId": project["id"], "itemId": item_id,
                      "fieldId": field["id"], "value": field_value})
    print(f"{len(plans)} field updates ({'dry run' if dry_run else 'write'})", flush=True)
    if not dry_run:
        for plan in plans:
            project_query(UPDATE, input=plan)


if __name__ == "__main__":
    main()

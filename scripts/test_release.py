#!/usr/bin/env python3
"""Return the current protected test SHA after successful push CI."""

import argparse
import json
import re
import sys
from urllib.request import Request, urlopen

REPOSITORY = "albazrov/reminder_bot"
API = f"https://api.github.com/repos/{REPOSITORY}"
WORKFLOW = ".github/workflows/deploy.yml"
TEST_CHECK = "Модульные тесты"


def request(path):
    req = Request(
        f"{API}/{path}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "reminderbot-test-deploy"},
    )
    with urlopen(req, timeout=15) as response:
        return json.load(response)


def approved_sha(branch_name="test"):
    if branch_name not in {"test", "main"}:
        raise ValueError("Недопустимая ветка релиза")
    branch = request(f"branches/{branch_name}")
    if not branch["protected"]:
        raise RuntimeError(f"Ветка {branch_name} не защищена")
    sha = branch["commit"]["sha"]
    if re.fullmatch(r"[a-f0-9]{40}", sha) is None:
        raise RuntimeError("GitHub вернул некорректный SHA")
    runs = request(
        f"actions/workflows/deploy.yml/runs?branch={branch_name}&event=push&head_sha={sha}&per_page=1"
    )["workflow_runs"]
    if not runs:
        return None
    run = runs[0]
    if (
        run["head_sha"] != sha
        or run["head_branch"] != branch_name
        or run["event"] != "push"
        or run["path"] != WORKFLOW
        or run["head_repository"]["full_name"] != REPOSITORY
    ):
        raise RuntimeError(f"GitHub вернул запуск, не соответствующий релизу {branch_name}")
    # For main the deploy job itself is waiting for the host to finish.
    running_prod = branch_name == "main" and run["status"] == "in_progress"
    if not running_prod and (run["status"] != "completed" or run["conclusion"] != "success"):
        return None
    # Workflow может завершиться успехом и при пропущенных job.
    jobs = request(f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs")["jobs"]
    if not any(job["name"] == TEST_CHECK and job["conclusion"] == "success" for job in jobs):
        return None
    if running_prod and not any(
        job["name"] == "Развертывание prod" and job["status"] == "in_progress" for job in jobs
    ):
        return None
    rules = request(f"rules/branches/{branch_name}")
    if not any(rule["type"] == "pull_request" for rule in rules) or not any(
        rule["type"] == "required_status_checks"
        and any(check["context"] == TEST_CHECK
                for check in rule["parameters"]["required_status_checks"])
        for rule in rules
    ):
        raise RuntimeError(f"Для {branch_name} обязательны pull request и модульные тесты")
    if request(f"branches/{branch_name}")["commit"]["sha"] != sha:
        return None
    return sha


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected", help="потребовать совпадение с этим SHA")
    parser.add_argument("--branch", choices=("test", "main"), default="test")
    args = parser.parse_args()
    try:
        sha = approved_sha(args.branch)
        if args.expected and sha != args.expected:
            raise RuntimeError(f"Релиз {args.branch} изменился или его CI ещё не прошёл")
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        print(f"Проверка релиза {args.branch}: {error}", file=sys.stderr)
        return 1
    if sha:
        print(sha)
    else:
        print(f"Для текущего SHA {args.branch} пока нет успешной проверки релиза.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

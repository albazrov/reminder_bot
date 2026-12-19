"""Read-only preflight for the reminder_bot issue-to-deploy pilot."""

import argparse
import hashlib
import json
import re
import subprocess
from datetime import datetime
from pathlib import Path


REPOSITORY = "albazrov/reminder_bot"
PILOT_APPROVER = "albazrov"
START_LABEL = "agent:auto"
RELEASE_MODES = {"test-only", "prod-auto", "prod-after-approval"}
REQUIRED_SECTIONS = ("Цель", "Критерии приёмки", "Тестирование", "Режим выпуска")
SECTION = re.compile(r"^###[ \t]+([^\n]+?)[ \t]*$", re.MULTILINE)
CRITERION = re.compile(r"^[ \t]*[-*][ \t]+(?:\[[ xX]\][ \t]+|(?!\[[ xX]\]))\S", re.MULTILINE)
ISSUE_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      body url state lastEditedAt updatedAt
      labels(first: 100) { nodes { name } }
    }
  }
}
"""


def parse_form(body):
    body = re.sub(r"<!--.*?(?:-->|\Z)", "", body, flags=re.DOTALL)
    matches = list(SECTION.finditer(body))
    sections = {}
    for index, match in enumerate(matches):
        name = match[1].strip()
        if name in sections:
            raise ValueError(f"Раздел «{name}» указан дважды.")
        end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        value = body[match.end():end].strip()
        sections[name] = "" if value == "_No response_" else value
    missing = [field for field in REQUIRED_SECTIONS if not sections.get(field)]
    if missing:
        raise ValueError("Заполните разделы " + ", ".join(missing) + ".")
    if not CRITERION.search(sections["Критерии приёмки"]):
        raise ValueError("Критерии приёмки должны содержать хотя бы один пункт списка.")
    mode = sections["Режим выпуска"]
    if mode.startswith("`") and mode.endswith("`"):
        mode = mode[1:-1]
    if mode not in RELEASE_MODES:
        raise ValueError("Режим выпуска должен быть test-only, prod-auto или prod-after-approval.")
    if mode == "prod-after-approval" and not sections.get("Ручная приёмка"):
        raise ValueError("Опишите ручную приёмку в тестовом боте.")
    return mode


def github_time(value):
    # Python 3.10 requires an explicit offset for ISO 8601 UTC timestamps.
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def start_authorization(issue, events):
    if issue["state"] != "OPEN":
        return False, "Задача закрыта."
    if START_LABEL not in {label["name"] for label in issue["labels"]["nodes"]}:
        return False, f"Метка {START_LABEL} отсутствует."
    changes = [
        event for event in events
        if event["event"] in {"labeled", "unlabeled"}
        and (event.get("label") or {}).get("name") == START_LABEL
    ]
    latest = max(changes, key=lambda event: event["id"], default=None)
    if (not latest or latest["event"] != "labeled"
            or (latest.get("actor") or {}).get("login") != PILOT_APPROVER):
        return False, f"Для пилота поставить метку должен {PILOT_APPROVER}."
    edited = issue["lastEditedAt"]
    if edited and (
        not latest.get("created_at") or github_time(edited) >= github_time(latest["created_at"])
    ):
        return False, "Описание изменилось. Подтвердите обновлённую задачу повторной установкой метки."
    return True, "Разрешение на пилот подтверждено."


def gh_json(*arguments):
    result = subprocess.run(
        ["gh", *arguments], capture_output=True, text=True, timeout=30, check=False,
    )
    if result.returncode:
        raise RuntimeError(f"GitHub CLI завершился с кодом {result.returncode}.")
    return json.loads(result.stdout)


def preview(body):
    mode = parse_form(body)
    stages = [
        "Разработка, тесты и локальное ревью в dev",
        "PR dev → test, CI и ревью CodeRabbit",
        "Разрешение на слияние в test и проверка CI после слияния",
        "Проверка SHA test и запуска ботов на Raspberry Pi и Debian",
    ]
    if mode == "prod-after-approval":
        stages.append("Ручная приёмка")
    if mode != "test-only":
        stages.extend((
            "PR test → main, CI и ревью CodeRabbit",
            "Разрешение на слияние в main и выпуск в прод",
            "Проверка SHA main и службы prod на Debian",
        ))
    return {"режим": mode, "этапы": stages, "хеш описания": hashlib.sha256(body.encode("utf-8")).hexdigest()}


def read_issue(number):
    owner, name = REPOSITORY.split("/")
    response = gh_json("api", "graphql", "-f", f"query={ISSUE_QUERY}", "-f", f"owner={owner}",
                       "-f", f"name={name}", "-F", f"number={number}")
    repository = response["data"]["repository"]
    issue = repository["issue"] if repository is not None else None
    if issue is None:
        raise ValueError(f"Задача #{number} не найдена в {REPOSITORY}.")
    return issue


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--body-file", type=Path, help="Локальный черновик задачи")
    source.add_argument("--issue", type=int, help="Номер открытой issue")
    args = parser.parse_args()
    try:
        if args.body_file:
            plan = preview(args.body_file.read_text(encoding="utf-8"))
            plan.update({"источник": "локальный черновик", "разрешение на запуск": False})
        else:
            if args.issue < 1:
                raise ValueError("Номер issue должен быть положительным.")
            issue = read_issue(args.issue)
            plan = preview(issue["body"] or "")
            pages = gh_json(
                "api", f"repos/{REPOSITORY}/issues/{args.issue}/events?per_page=100",
                "--paginate", "--slurp",
            )
            allowed, reason = start_authorization(issue, (event for page in pages for event in page))
            branch = gh_json("api", f"repos/{REPOSITORY}/branches/dev")
            if read_issue(args.issue) != issue:
                raise ValueError("Задача изменилась во время проверки. Повторите предпросмотр.")
            plan.update({"источник": issue["url"], "базовый SHA dev": branch["commit"]["sha"],
                         "разрешение на запуск": allowed, "проверка разрешения": reason})
        print(json.dumps(plan, ensure_ascii=False, indent=2))
    except (KeyError, TypeError):
        parser.exit(2, "Ошибка предпросмотра. Неполный ответ GitHub.\n")
    except (ValueError, RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
        parser.exit(2, f"Ошибка предпросмотра. {exc}\n")


if __name__ == "__main__":
    main()

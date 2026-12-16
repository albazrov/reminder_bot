"""Local diagnostics for the running process; no network or elevated commands."""
from __future__ import annotations

import ast
import os
import platform
import re
import socket
import sqlite3
import stat
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SHA = re.compile(r"[0-9a-f]{40}")


def archive_build(project: Path) -> tuple[str | None, str | None]:
    # Read source directly: a preserved .pyc can otherwise report an older SHA
    # when equal-length archives happen to share the same commit timestamp.
    fd = -1
    try:
        fd = os.open(project / "bot" / "build_version.py",
                     os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
            return None, None
        tree = ast.parse(os.read(fd, 4097).decode("utf-8"))
        values = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                if isinstance(target, ast.Name) and target.id in {"COMMIT_SHA", "COMMIT_TIME"}:
                    value = ast.literal_eval(node.value)
                    if isinstance(value, str):
                        values[target.id] = value
        return values.get("COMMIT_SHA"), values.get("COMMIT_TIME")
    except (OSError, UnicodeError, SyntaxError, ValueError, TypeError):
        return None, None
    finally:
        if fd >= 0:
            os.close(fd)


def active_build(project: Path, exported_sha: str | None = None,
                 exported_time: str | None = None) -> tuple[str | None, str | None]:
    if exported_sha is None:
        exported_sha, exported_time = archive_build(project)
    if exported_sha is not None and SHA.fullmatch(exported_sha):
        return exported_sha, exported_time
    # Development checkout only. Never accept a repository above the code root.
    try:
        result = subprocess.run(
            ["git", "-C", str(project), "rev-parse", "--show-toplevel", "HEAD"],
            capture_output=True, text=True, timeout=2, check=True,
        ).stdout.splitlines()
        if len(result) == 2 and Path(result[0]).resolve() == project.resolve() and SHA.fullmatch(result[1]):
            dirty = subprocess.run(
                ["git", "-C", str(project), "status", "--porcelain", "--untracked-files=normal"],
                capture_output=True, text=True, timeout=2, check=True,
            ).stdout.strip()
            if not dirty:
                return result[1], None
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None, None


def read_install_marker(path: Path | None) -> tuple[str | None, str | None]:
    if path is None:
        return None, None
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 128:
            return None, None
        value = os.read(fd, 129).decode("ascii").strip()
        if not SHA.fullmatch(value):
            return None, None
        return value, datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat()
    except (OSError, UnicodeError, ValueError, OverflowError):
        return None, None
    finally:
        if fd >= 0:
            os.close(fd)


def operating_system_name() -> str:
    try:
        release = platform.freedesktop_os_release()
        return release.get("PRETTY_NAME") or release.get("NAME") or platform.system()
    except (OSError, AttributeError):
        return platform.system()


@dataclass
class SystemInfo:
    environment: str
    host: str
    operating_system: str
    build_sha: str | None
    commit_time: str | None
    started_at: str
    marker: Path | None
    _recorded: bool = False

    @classmethod
    def create(cls, project: Path, *, environment: str | None = None):
        environment = environment or os.environ.get("REMINDER_BOT_ENV", project.name)
        if environment not in {"test", "prod"}:
            environment = "dev"
        sha, commit_time = active_build(project)
        if environment == "test":
            marker = project.parent / ".test-deploy" / "installed"
        elif environment == "prod" and project.name == "prod":
            marker = project.parent / "release" / "installed"
        else:
            marker = None
        try:
            host = socket.gethostname()
        except OSError:
            host = "неизвестный хост"
        return cls(environment, host, operating_system_name(), sha, commit_time,
                   datetime.now(timezone.utc).isoformat(), marker)

    def record_confirmed_install(self, registry) -> bool:
        if self._recorded:
            return True
        installed_sha, installed_at = read_install_marker(self.marker)
        if self.build_sha is None or installed_sha != self.build_sha or registry is None:
            return False
        try:
            registry.record_system_update(self.environment, self.host, installed_sha, installed_at)
        except (sqlite3.Error, OSError, ValueError):
            return False
        self._recorded = True
        return True

    def snapshot(self, registry) -> dict:
        installed_sha, installed_at = read_install_marker(self.marker)
        history = []
        if registry is not None:
            try:
                history = registry.list_system_updates(self.environment, self.host, limit=5)
            except (sqlite3.Error, OSError):
                pass
        return {
            "environment": self.environment, "host": self.host,
            "operating_system": self.operating_system, "build_sha": self.build_sha,
            "started_at": self.started_at, "installed_sha": installed_sha,
            "installed_at": installed_at, "history": history,
        }


def _local_time(value: str | None, tz) -> str:
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            return "нет данных"
        return moment.astimezone(tz).strftime("%d.%m.%Y %H:%M:%S")
    except (AttributeError, TypeError, ValueError, OverflowError):
        return "нет данных"


def render_system_info(data: dict, tz) -> str:
    from .ui import code

    active = data.get("build_sha")
    installed = data.get("installed_sha")
    host = data.get("host") or "нет данных"
    lines = [
        "ℹ️ О системе", "", f"Окружение: {data.get('environment', 'dev').upper()}",
        f"Хост: {data.get('operating_system', 'нет данных')} · {host}",
        f"Активный SHA: {code(active) if active else 'нет данных'}",
        f"Бот запущен: {_local_time(data.get('started_at'), tz)}",
    ]
    if installed and installed == active:
        lines.append(f"Сборка установлена: {_local_time(data.get('installed_at'), tz)}")
    elif installed:
        lines += [f"Установленный SHA: {code(installed)}",
                  f"Установленная сборка: {_local_time(data.get('installed_at'), tz)}"]
        lines.append("Запущенная версия отличается от маркера установки." if active else
                     "Сравнение версий недоступно: активный SHA не определён.")
    else:
        lines.append("Установка: нет данных")
    lines += [f"Часовой пояс: {tz}", "", "Последние обновления бота:"]
    history = data.get("history") or []
    if not history:
        lines.append("Нет сохранённых сведений об успешных установках.")
    for row in history[:5]:
        sha = row.get("sha")
        identifier = code(sha[:12]) if isinstance(sha, str) and SHA.fullmatch(sha) else "нет данных"
        lines.append(f"{_local_time(row.get('installed_at'), tz)} · {identifier}")
    return "\n".join(lines)

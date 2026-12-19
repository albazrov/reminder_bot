"""Local UI diagnostics with separately refreshed public release metadata."""
from __future__ import annotations

import ast
import asyncio
import math
import logging
import os
import platform
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

SHA = re.compile(r"[0-9a-f]{40}")


def _read_stat_file(path: Path, limit: int = 65536) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("Invalid statistics file")
        raw = os.read(fd, limit + 1)
        if len(raw) > limit:
            raise ValueError("Statistics file exceeds limit")
        return raw.decode("ascii")
    finally:
        os.close(fd)


def local_resources(project: Path, *, proc: Path = Path("/proc")) -> dict:
    """Available capacity and node uptime; unsupported statistics stay unknown."""
    result = dict(disk_total=None, disk_available=None, ram_total=None,
                  ram_available=None, uptime_seconds=None)
    try:
        disk = shutil.disk_usage(project)
        if disk.total > 0 and 0 <= disk.free <= disk.total:
            result.update(disk_total=disk.total, disk_available=disk.free)
    except (OSError, ValueError):
        pass
    try:
        values = {name: int(number) * 1024 for name, number in re.findall(
            r"^(MemTotal|MemAvailable):\s+([0-9]+)\s+kB\s*$",
            _read_stat_file(proc / "meminfo"), re.M,
        )}
        total, available = values["MemTotal"], values["MemAvailable"]
        if 0 < total < 2**63 and 0 <= available <= total:
            result.update(ram_total=total, ram_available=available)
    except (OSError, KeyError, ValueError, UnicodeError):
        pass
    try:
        uptime = float(_read_stat_file(proc / "uptime", 256).split()[0])
        if math.isfinite(uptime) and 0 <= uptime < 2**53:
            result["uptime_seconds"] = int(uptime)
    except (OSError, IndexError, ValueError, UnicodeError):
        pass
    return result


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
    project: Path | None = None
    _release_attempts: dict[str, int] = field(default_factory=dict, repr=False)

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
                   datetime.now(timezone.utc).isoformat(), marker, project=project)

    async def refresh_release_metadata(self, registry) -> None:
        """Background public metadata lookup; no credentials and no UI requests."""
        from .release_info import fetch_release

        branch = {"test": "test", "prod": "main"}.get(self.environment)
        if branch is None or registry is None:
            return
        installed, _ = read_install_marker(self.marker)
        history = await asyncio.to_thread(
            registry.list_system_updates, self.environment, self.host, limit=5,
        )
        candidates = [sha for sha in dict.fromkeys((self.build_sha, installed, *(row.get("sha") for row in history)))
                      if isinstance(sha, str) and SHA.fullmatch(sha)]
        self._release_attempts = {sha: count for sha, count in self._release_attempts.items() if sha in candidates}
        missing = []
        for sha in candidates:
            if await asyncio.to_thread(registry.release_metadata, sha, branch) is None:
                missing.append(sha)
        if missing:
            # Try each unknown revision before retrying a failed one. The active
            # revision wins ties; failures remain retryable without blocking history.
            sha = min(missing, key=lambda value: self._release_attempts.get(value, 0))
            self._release_attempts[sha] = self._release_attempts.get(sha, 0) + 1
            value = await fetch_release(sha, branch)
            await asyncio.to_thread(registry.store_release_metadata, value)
            # Bound each tick to one missing revision and its issue refs.

    def record_confirmed_install(self, registry) -> bool:
        if self._recorded:
            return True
        installed_sha, installed_at = read_install_marker(self.marker)
        if self.build_sha is None or installed_sha != self.build_sha or registry is None:
            return False
        try:
            registry.record_system_update(self.environment, self.host, installed_sha, installed_at)
        except (sqlite3.Error, OSError, ValueError):
            logger.warning("Не удалось записать установленный релиз", exc_info=True)
            return False
        self._recorded = True
        return True

    def snapshot(self, registry) -> dict:
        installed_sha, installed_at = read_install_marker(self.marker)
        history = None
        release = installed_release = None
        branch = {"test": "test", "prod": "main"}.get(self.environment)
        if registry is not None:
            try:
                history = registry.list_system_updates(self.environment, self.host, limit=5)
            except (sqlite3.Error, OSError):
                logger.warning("Не удалось прочитать историю релизов", exc_info=True)
            try:
                release = registry.release_metadata(self.build_sha, branch)
                installed_release = registry.release_metadata(installed_sha, branch)
                for row in history or []:
                    row["release"] = registry.release_metadata(row.get("sha"), branch)
            except (sqlite3.Error, OSError):
                logger.warning("Не удалось прочитать сведения о PR релизов", exc_info=True)
        return {
            "environment": self.environment, "host": self.host,
            "operating_system": self.operating_system, "build_sha": self.build_sha,
            "started_at": self.started_at, "installed_sha": installed_sha,
            "installed_at": installed_at, "history": history,
            "release": release, "installed_release": installed_release,
            "resources": local_resources(self.project or (self.marker.parent if self.marker else Path.cwd())),
        }


def _local_time(value: str | None, tz) -> str:
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            return "нет данных"
        return moment.astimezone(tz).strftime("%d.%m.%Y %H:%M:%S")
    except (AttributeError, TypeError, ValueError, OverflowError):
        return "нет данных"


def _capacity(available, total) -> str:
    if (type(available) is not int or type(total) is not int
            or not 0 <= available <= total < 2**63 or total <= 0):
        return "нет данных"
    def amount(value):
        if value >= 1024**3:
            return f"{value / 1024**3:.1f} ГиБ".replace(".", ",")
        return f"{value / 1024**2:.0f} МиБ"
    return f"{amount(available)} из {amount(total)}"


def _uptime(seconds) -> str:
    if type(seconds) is not int or not 0 <= seconds < 2**53:
        return "нет данных"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    return f"{days:02d} дн. {hours:02d} ч. {rest // 60:02d} мин."


def render_system_info(data: dict, tz) -> str:
    from .ui import github_link
    from .release_info import WEB_ROOT, validate_release

    active, installed = data.get("build_sha"), data.get("installed_sha")
    branch = {"test": "test", "prod": "main"}.get(data.get("environment"))
    release = validate_release(data.get("release"), active, branch)
    installed_release = validate_release(data.get("installed_release"), installed, branch)
    def pr_link(metadata):
        if metadata is None:
            return "нет данных"
        number = metadata["pr"]
        return github_link(f"{WEB_ROOT}/pull/{number}", f"PR #{number}")
    resources = data.get("resources") or {}
    host = data.get("host") or "нет данных"
    lines = [
        "ℹ️ О системе", "", f"Окружение: {data.get('environment', 'dev').upper()}",
        f"Хост: {data.get('operating_system', 'нет данных')} · {host}",
        f"Релиз: {pr_link(release)}",
    ]
    if release is None:
        lines.append("Задачи: нет данных")
    elif release["issues"]:
        lines.append("Задачи: " + " · ".join(
            github_link(f"{WEB_ROOT}/issues/{number}", f"#{number}")
            for number in release["issues"]
        ))
    else:
        lines.append("Задачи: не указаны в описании PR")
    lines.append(f"Бот запущен: {_local_time(data.get('started_at'), tz)}")
    if installed and installed == active:
        lines.append(f"Сборка установлена: {_local_time(data.get('installed_at'), tz)}")
    elif installed:
        lines += [f"Установленный релиз: {pr_link(installed_release)}",
                  f"Установленная сборка: {_local_time(data.get('installed_at'), tz)}"]
        lines.append("Запущенная версия отличается от маркера установки." if active else
                     "Сравнение версий недоступно: активная версия не определена.")
    else:
        lines.append("Установка: нет данных")
    lines += [
        "", "Диск: свободно " + _capacity(resources.get("disk_available"), resources.get("disk_total")),
        "RAM: доступно " + _capacity(resources.get("ram_available"), resources.get("ram_total")),
        "Узел работает: " + _uptime(resources.get("uptime_seconds")),
        f"Часовой пояс: {tz}", "", "Последние обновления бота:",
    ]
    history = data.get("history") or []
    if data.get("history") is None:
        lines.append("Нет данных.")
    elif not history:
        lines.append("Нет сохранённых сведений об успешных установках.")
    for row in history[:5]:
        metadata = validate_release(row.get("release"), row.get("sha"), branch)
        lines.append(f"{_local_time(row.get('installed_at'), tz)} · {pr_link(metadata)}")
    return "\n".join(lines)

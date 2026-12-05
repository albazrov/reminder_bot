#!/usr/bin/env python3
"""Проверка и замена SQLite test на новом сервере."""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


def require_stopped_service():
    state = subprocess.check_output(
        ["systemctl", "show", "reminderbot-test.service", "-p", "ActiveState",
         "-p", "MainPID", "-p", "LoadState"], text=True
    )
    if not {"ActiveState=inactive", "MainPID=0", "LoadState=loaded"} <= set(state.splitlines()):
        raise RuntimeError("Остановите reminderbot-test.service перед импортом")


def check_database(path):
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError("SQLite не прошла проверку целостности")
        tables = {name for name, in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        if not {"services", "service_tasks", "group_reminders"} <= tables:
            raise RuntimeError("В SQLite отсутствуют обязательные таблицы бота")


def stage_archive(path, target):
    with tarfile.open(path, "r:gz") as archive:
        members = archive.getmembers()
        if (len(members) != 2 or {item.name for item in members}
                != {"database.sqlite3", "manifest.json"} or not all(item.isfile() for item in members)):
            raise RuntimeError("Несовместимый состав архива")
        if archive.getmember("manifest.json").size > 65536:
            raise RuntimeError("Manifest слишком велик")
        with archive.extractfile("manifest.json") as stream:
            manifest = json.load(stream)
        if manifest["format"] != 1 or manifest["environment"] != "test":
            raise RuntimeError("Требуется архив test формата 1")
        metadata = manifest["database"]
        member = archive.getmember("database.sqlite3")
        if metadata["name"] != member.name or metadata["bytes"] != member.size:
            raise RuntimeError("Имя или размер базы не совпадают с manifest")
        with archive.extractfile(member) as source, target.open("xb") as destination:
            shutil.copyfileobj(source, destination)
    digest = hashlib.sha256()
    with target.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != metadata["sha256"]:
        raise RuntimeError("Контрольная сумма SHA-256 не совпадает")
    check_database(target)
    return digest.hexdigest()


def require_stopped_deployment():
    states = subprocess.check_output(
        ["systemctl", "show", "reminderbot-test-deploy.timer", "reminderbot-test-deploy.service",
         "-p", "ActiveState", "--value"], text=True
    ).split()
    if states != ["inactive", "inactive"]:
        raise RuntimeError("Остановите таймер и дождитесь завершения службы обновления")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    project = Path("/srv/reminder_bot/test").resolve(strict=True)
    if os.getuid() == 0 or Path.cwd().resolve() != project:
        parser.error("Запустите из /srv/reminder_bot/test от пользователя reminderbot")

    sys.path.insert(0, str(project))
    from bot.backup import application_instance_lock
    from bot.config import backup_directory, service_registry_path

    os.umask(0o077)
    require_stopped_deployment()
    require_stopped_service()
    database = service_registry_path()
    if (database.is_symlink() or not database.is_file()
            or not database.resolve().is_relative_to(project)
            or database.stat().st_uid != os.getuid()):
        raise RuntimeError("Ожидается существующая SQLite внутри каталога test")

    backup_root = backup_directory()
    if backup_root is None:
        raise RuntimeError("Укажите REMINDER_BOT_BACKUP_DIR")
    backups = backup_root / "test" / "pre-import"
    backups.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (backups.is_symlink() or backups.resolve() != backups
            or backups.stat().st_uid != os.getuid() or backups.stat().st_mode & 0o077):
        raise RuntimeError("Каталог копий для отката должен быть приватным")

    with (
        application_instance_lock(Path("/run/reminderbot-test")),
        tempfile.TemporaryDirectory(prefix=".import-test-db-", dir=database.parent) as temp,
    ):
        target = Path(temp) / "database.sqlite3"
        digest = stage_archive(args.archive, target)
        require_stopped_deployment()
        require_stopped_service()
        if any(Path(f"{database}{suffix}").exists() or Path(f"{database}{suffix}").is_symlink()
               for suffix in ("-wal", "-shm", "-journal")):
            raise RuntimeError("Обнаружены SQLite sidecar-файлы. Убедитесь, что все процессы остановлены.")
        check_database(database)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        rollback = backups / f"database-before-import-{timestamp}.sqlite3"
        with database.open("rb") as source, rollback.open("xb") as destination:
            shutil.copyfileobj(source, destination)
            destination.flush()
            os.fsync(destination.fileno())
        check_database(rollback)
        require_stopped_service()
        os.replace(target, database)

    print(f"SQLite test заменена. SHA-256: {digest}")
    print(f"Копия предыдущей базы: {rollback}")


if __name__ == "__main__":
    main()

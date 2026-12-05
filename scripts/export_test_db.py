#!/usr/bin/env python3
"""Экспорт согласованной копии SQLite для переноса test на другой хост."""

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tarfile
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--project-dir", type=Path, default=Path("/mnt/external_data/reminder_bot/test"),
        help="каталог развёрнутого test на Raspberry Pi",
    )
    parser.add_argument(
        "--output-dir", type=Path, default=Path.home() / "reminderbot-exports",
        help="каталог для приватного архива",
    )
    args = parser.parse_args()
    project_dir = args.project_dir.resolve(strict=True)
    if project_dir.name != "test" or not (project_dir / "bot/config.py").is_file():
        parser.error("--project-dir должен указывать на развёрнутый каталог test")

    sys.path.insert(0, str(project_dir))
    from bot.config import service_registry_path

    database = service_registry_path().resolve(strict=True)
    if not database.is_file():
        parser.error("SQLite test должна быть обычным файлом")

    os.umask(0o077)
    output_dir = args.output_dir.expanduser()
    output_dir.mkdir(parents=True, exist_ok=True)
    if output_dir.is_symlink() or output_dir.stat().st_uid != os.getuid():
        parser.error("каталог экспорта должен принадлежать текущему пользователю")

    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory(prefix=".export-test-", dir=output_dir) as temporary:
        stage = Path(temporary)
        copy = stage / "database.sqlite3"
        with (
            closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as source,
            closing(sqlite3.connect(copy)) as destination,
        ):
            source.backup(destination, pages=128)
            if destination.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("Копия SQLite не прошла проверку целостности")

        digest = hashlib.sha256()
        with copy.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        manifest = stage / "manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "format": 1,
                    "environment": "test",
                    "exported_at": now.isoformat(),
                    "database": {
                        "name": copy.name,
                        "bytes": copy.stat().st_size,
                        "sha256": digest.hexdigest(),
                    },
                },
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        staged_archive = stage / "export.tar.gz"
        with tarfile.open(staged_archive, "w:gz") as archive:
            archive.add(copy, arcname=copy.name)
            archive.add(manifest, arcname=manifest.name)
        target = output_dir / f"reminderbot-test-db-{now:%Y%m%dT%H%M%S%fZ}.tar.gz"
        os.link(staged_archive, target)
    print(target.resolve())


if __name__ == "__main__":
    main()

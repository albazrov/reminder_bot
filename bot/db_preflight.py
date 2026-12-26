"""Offline SQLite inventory and isolated restore rehearsal. Never starts the bot.

Stop *all* writers first (bot, web, CLI, timers), or supply a frozen filesystem
copy. Keep the output in a private directory outside the managed rotation.
An optional existing BackupManager snapshot must describe the same point in
time. Without it this verifies SQLite only, not the workbook or runtime cache.
No source database is opened by SQLite, even in read-only mode: WAL recovery
and creation of the shared memory index happen only in a disposable copy.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import struct
import sys
import tempfile
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .backup import BackupManager, _fsync_directory, _sha256, _write_private
from .reminder_journal import receipt_file_path
from .secure_fs import open_private_directory


DATABASE = "database.sqlite3"
RECEIPTS = receipt_file_path(Path(DATABASE)).name
MANIFEST = "preflight.json"
CHECKSUM = "preflight.sha256"
FORMAT = 1
SUFFIXES = ("", "-wal", "-shm", "-journal")


class PreflightError(Exception):
    """Only fixed, non-sensitive diagnostic messages may be printed by the CLI."""


def _require(condition, message):
    if not condition:
        raise PreflightError(message)


def _directory(path):
    os.close(open_private_directory(path))


def _file_info(path):
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
             and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
             "Требуется приватный обычный файл владельца без ссылок.")
    return info


@contextmanager
def _read_private(source):
    info = _file_info(source)
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        _require(os.path.samestat(info, os.fstat(fd)), "Файл изменился при открытии.")
        yield stream
        after = _file_info(source)
        _require(os.path.samestat(info, after) and info.st_size == after.st_size
                 and info.st_mtime_ns == after.st_mtime_ns and info.st_ctime_ns == after.st_ctime_ns,
                 "Файл изменился при чтении.")


def _copy(source, target):
    with _read_private(source) as stream:
        digest = hashlib.sha256()
        with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
                out.write(block)
            out.flush()
            os.fsync(out.fileno())
        _require(target.stat().st_size == os.fstat(stream.fileno()).st_size
                 and _sha256(target) == digest.hexdigest(), "При копировании изменилась контрольная сумма.")


def _sources(database):
    """Detect writers, including receipt creation/removal between the two copies."""
    files = {}
    for src, name in ((database, DATABASE), (receipt_file_path(database), RECEIPTS)):
        for suffix in SUFFIXES:
            path = src.with_name(src.name + suffix)
            try:
                info = _file_info(path)
            except FileNotFoundError:
                continue
            _require(not suffix or name in files, "Обнаружен служебный файл без своей базы.")
            _require(suffix != "-journal" or not info.st_size,
                     "Непустой rollback-журнал требует отдельной проверки.")
            files[name + suffix] = (path, info.st_dev, info.st_ino, info.st_size,
                                    info.st_mtime_ns, info.st_ctime_ns)
    _require(DATABASE in files, "Исходная база не найдена.")
    return files


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _json_kind(value):
    if value is None:
        return "sql_null"
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError, RecursionError):
        return "invalid"
    if isinstance(parsed, dict):
        return "object"
    if isinstance(parsed, list):
        return "array"
    return "null" if parsed is None else "scalar"


def _legacy_plans(db):
    """Distinguish old snapshots from approvals with explicitly empty data."""
    counts = Counter()
    cursor = db.execute("SELECT * FROM schedule_plans")
    columns = [field[0] for field in cursor.description]
    for row in cursor:
        plan = dict(zip(columns, row))
        if plan.get("approved_json") is not None:
            counts["approved"] += 1
            for name in ("approved_tasks", "approved_slot_days", "served_offsets"):
                if plan.get(name + "_json") is None:
                    counts["without_" + name] += 1
        if plan.get("message_id") is not None and plan.get("message_ids_json") is None:
            counts["only_first_message_id"] += 1
        baseline = plan.get("baseline_json")
        if _json_kind(baseline) == "object" and "last_telegram" not in json.loads(baseline):
            counts["baseline_without_last_telegram"] += 1
    return dict(counts)


def _inventory(db, *, spool=False):
    """No row values, defaults, SQL text or Telegram identifiers in the report."""
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA query_only=ON")
    _require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
             "Не пройдена проверка целостности SQLite.")
    _require(db.execute("PRAGMA foreign_key_check").fetchone() is None,
             "Обнаружены нарушения внешних ключей.")
    objects = db.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"
    ).fetchall()
    result = {
        "user_version": db.execute("PRAGMA user_version").fetchone()[0],
        "application_id": db.execute("PRAGMA application_id").fetchone()[0],
        "integrity_check": "ok", "foreign_key_violations": 0,
        "schema_sha256": hashlib.sha256(repr(objects).encode()).hexdigest(),
        "schema_objects": [
            {"type": kind, "name": name, "table": parent,
             "definition_sha256": hashlib.sha256((sql or "").encode()).hexdigest()}
            for kind, name, parent, sql in objects
        ],
        "tables": {},
    }
    tables = result["tables"]
    for kind, name, _, _ in objects:
        if kind != "table":
            continue
        table = _quote(name)
        columns = db.execute(f"PRAGMA table_xinfo({table})").fetchall()
        indexes = []
        for _, index, unique, origin, partial in db.execute(f"PRAGMA index_list({table})"):
            keys = db.execute(f"PRAGMA index_xinfo({_quote(index)})")
            indexes.append({
                "name": index, "unique": bool(unique), "origin": origin, "partial": bool(partial),
                "columns": [list(row) for row in keys],
            })
        json_columns = {i: Counter() for i, col in enumerate(columns) if col[1].endswith("_json")}
        count = 0
        digest = hashlib.sha256()
        for row in db.execute(f"SELECT * FROM {table} NOT INDEXED"):
            # Compare every value, including all composite delivery keys, with
            # the restored database. No individual row digests leave this loop.
            digest.update(repr(row).encode("utf-8") + b"\n")
            for i, counts in json_columns.items():
                counts[_json_kind(row[i])] += 1
            count += 1
        tables[name] = {
            "rows": count, "content_sha256": digest.hexdigest(),
            "columns": [{"name": col[1], "type": col[2], "not_null": bool(col[3]),
                         "pk": col[5], "hidden": col[6]} for col in columns],
            "indexes": sorted(indexes, key=lambda x: x["name"]),
            "foreign_keys": [list(row) for row in db.execute(f"PRAGMA foreign_key_list({table})")],
            "json_shapes": {columns[i][1]: dict(counter) for i, counter in json_columns.items()},
        }
    if spool:
        # _defer_send inserts positional values. _replay_sends reads every
        # field by name and removes each restored entry by its unique key.
        columns = tables.get("receipts", {}).get("columns", [])
        _require([col["name"] for col in columns] == [
            "key", "service", "reminder", "day", "source", "ttl", "request", "planned",
            "chat", "mid", "queued", "sent", "body", "edited",
        ] and [col["name"] for col in columns if col["pk"]] == ["key"]
                 and not any(col["hidden"] for col in columns),
                 "Неизвестный формат отложенных квитанций Telegram.")
        try:
            db.execute("SELECT * FROM receipts ORDER BY rowid LIMIT 0")
        except sqlite3.OperationalError as error:
            raise PreflightError("Недоступен порядок обработки квитанций Telegram.") from error
    else:
        _require("services" in tables and any(c["name"] == "id" for c in tables["services"]["columns"]),
                 "База не содержит справочник служений reminder_bot.")
        if "schedule_plans" in tables:
            result["schedule_history"] = _legacy_plans(db)
        if "reminder_journal" in tables:
            names = {c["name"] for c in tables["reminder_journal"]["columns"]}
            conditions = (
                ("receipt_pending", "receipt_pending", "receipt_pending=1"),
                ("edit_event_due", "edit_event_due", "edit_event_due IS NOT NULL"),
                ("active", "status", "status IN ('queued','send_retry','delete_pending','delete_retry')"),
                ("delivery_key", "delivery_key", "delivery_key IS NOT NULL"),
                ("dispatch_key", "dispatch_key", "dispatch_key IS NOT NULL"),
            )
            result["journal"] = {
                label: db.execute(f"SELECT count(*) FROM reminder_journal WHERE {where}").fetchone()[0]
                for label, column, where in conditions if column in names
            }
    return result


def _inspect_copy(path, *, spool=False):
    with closing(sqlite3.connect(path, timeout=1)) as db:
        return _inventory(db, spool=spool)


def _wal_sum(data, order, state=(0, 0)):
    # SQLite file format §4.2. The checksum excludes frame salts and the
    # stored checksum itself. Words use the byte order given by the header.
    left, right = state
    for first, second in struct.iter_unpack(order + "II", data):
        left = (left + first + right) & 0xFFFFFFFF
        right = (right + second + left) & 0xFFFFFFFF
    return left, right


def _check_wal_header(wal, page):
    with wal.open("rb") as stream:
        header = stream.read(32)
    _require(len(header) == 32, "Обрезан заголовок WAL.")
    magic, version, size, sequence, salt, nonce, left, right = struct.unpack(">8I", header)
    order = ">" if magic & 1 else "<"
    _require(magic in (0x377F0682, 0x377F0683) and version == 3007000 and size == page
             and _wal_sum(header[:24], order) == (left, right), "Повреждён заголовок WAL.")
    return order, sequence, salt, nonce


def _check_wal_tail(raw, wal, page, allocated, header):
    """Check surviving checksum links in each generation after a RESTART."""
    order, sequence, salt, nonce = header
    stride = page + 24
    with wal.open("rb") as stream, raw.open("rb") as base:
        # PASSIVE writes current pages to the private base file. Inspect its
        # pre-checkpoint contents first, then compare the boundary with SQLite.
        frames = 0
        while frames < allocated:
            stream.seek(32 + frames * stride + 8)
            if stream.read(8) != struct.pack(">II", salt, nonce):
                break
            frames += 1
        if frames == allocated:
            return frames
        _require(frames, "В WAL нет кадров текущего поколения.")
        stream.seek(32 + frames * stride - page - 8)
        prior = struct.unpack(">II", stream.read(8))
        stream.seek(page, os.SEEK_CUR)
        last_age, last_nonce = 0, nonce
        group_size = 0
        checkpointed_pages = set()
        singleton_confirmed = False
        for _ in range(frames, allocated):
            frame = stream.read(stride)
            _require(len(frame) == stride, "Обрезан кадр WAL.")
            number, _, old_salt, old_nonce, left, right = struct.unpack(">6I", frame[:24])
            age = (salt - old_salt) & 0xFFFFFFFF
            _require(number and 0 < age <= sequence and old_nonce != nonce
                     and (age > last_age or (age == last_age and old_nonce == last_nonce)),
                     "Не удалось подтвердить поколение WAL.")
            follows = _wal_sum(frame[:8] + frame[24:], order, prior) == (left, right)
            if age != last_age:
                # The predecessor in the old generation was overwritten. A
                # continuation of the newer chain with changed salts is damage.
                _require(not follows, "Повреждена граница поколений WAL.")
                _require(group_size != 1 or singleton_confirmed, "Непроверенный одиночный кадр WAL.")
                group_size = 0
            else:
                _require(follows, "Повреждена цепочка кадров WAL.")
            # Newer generations come first. A later checkpoint of this
            # same page can supersede an older singleton. Only a byte match
            # against the frozen database establishes that evidence.
            if number not in checkpointed_pages:
                base.seek((number - 1) * page)
                if base.read(page) == frame[24:]:
                    checkpointed_pages.add(number)
            if not group_size:
                singleton_confirmed = number in checkpointed_pages
            prior = left, right
            group_size += 1
            last_age, last_nonce = age, old_nonce
        _require(group_size != 1 or singleton_confirmed, "Непроверенный одиночный кадр WAL.")

    return frames


def _backup(raw, dest):
    """SQLite reads the private raw copy and replays its WAL, not the source."""
    wal = raw.with_name(raw.name + "-wal")
    wal_size = wal.stat().st_size if wal.exists() else 0
    with closing(sqlite3.connect(raw, timeout=1)) as db:
        if wal_size:
            page = db.execute("PRAGMA page_size").fetchone()[0]
            _require(wal_size >= 32 and (wal_size - 32) % (page + 24) == 0,
                     "Повреждён или обрезан WAL.")
            allocated = (wal_size - 32) // (page + 24)
            header = _check_wal_header(wal, page)
            expected = _check_wal_tail(raw, wal, page, allocated, header)
            busy, frames, applied = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            _require(not busy and frames == applied == expected,
                     "Не удалось однозначно восстановить все кадры WAL.")
        inventory = _inventory(db, spool=dest.name == RECEIPTS)
        _write_private(dest, b"")
        with closing(sqlite3.connect(dest)) as target:
            db.backup(target)
        with dest.open("rb") as stream:
            os.fsync(stream.fileno())
    return inventory


def _copy_snapshot(source, dest, environment):
    _directory(source)
    metadata = BackupManager._read_snapshot_metadata(source, environment)
    dest.mkdir(mode=0o700)
    for name in (*metadata["files"], "manifest.json"):
        _copy(source / name, dest / name)
    _fsync_directory(dest)
    return _sha256(dest / "manifest.json")


def _check_environment(environment):
    _require(environment in ("test", "prod"), "Неизвестное окружение.")


def _manifest_bytes(report):
    return json.dumps(report, sort_keys=True, indent=2).encode()


@contextmanager
def _verified_copy(bundle: Path, *, environment: str, expected_sha256: str | None):
    _check_environment(environment)
    _directory(bundle.parent)
    _directory(bundle)
    # Authenticate and parse the exact same bytes, even if a path is replaced.
    with _read_private(bundle / MANIFEST) as stream:
        manifest = stream.read()
    checksum = hashlib.sha256(manifest).hexdigest()
    with _read_private(bundle / CHECKSUM) as stream:
        recorded = stream.read(66).decode("ascii")
    _require(recorded in (checksum, checksum + "\n")
             and (expected_sha256 is None or expected_sha256 == checksum),
             "Контрольная сумма манифеста не совпала.")
    report = json.loads(manifest)
    _require(isinstance(report, dict) and report.get("format") == FORMAT
             and report.get("environment") == environment
             and isinstance(report.get("revision"), str) and re.fullmatch(r"[a-fA-F0-9]{7,64}", report["revision"]),
             "Неверная версия или окружение пакета.")
    databases = report["databases"]
    _require(isinstance(databases, dict) and set(databases) in ({DATABASE}, {DATABASE, RECEIPTS}),
             "Неверный список баз в пакете.")
    sizes = report.get("source_bytes")
    allowed_sources = {name + suffix for name in databases for suffix in SUFFIXES}
    _require(isinstance(sizes, dict) and databases.keys() <= sizes.keys() <= allowed_sources
             and all(type(size) is int and size >= 0 for size in sizes.values()),
             "Исходный список файлов не соответствует базам в пакете.")
    names = {MANIFEST, CHECKSUM, *databases}
    if report["snapshot_sha256"] is not None:
        names.add("snapshot")
    _require({path.name for path in bundle.iterdir()} == names, "Состав пакета изменился.")
    with tempfile.TemporaryDirectory(dir=bundle.parent, prefix=".restore-") as tmp:
        restored = Path(tmp)
        for name, metadata in databases.items():
            dest = restored / name
            _copy(bundle / name, dest)
            _require(_sha256(dest) == metadata["sha256"] and dest.stat().st_size == metadata["bytes"],
                     "Контрольная сумма или размер базы не совпали.")
            actual = _inspect_copy(dest, spool=name == RECEIPTS)
            _require(actual == metadata["inventory"], "Восстановленные данные не совпадают.")
        if "snapshot" in names:
            snapshot = restored / "snapshot"
            snapshot_hash = _copy_snapshot(bundle / "snapshot", snapshot, environment)
            _require(snapshot_hash == report["snapshot_sha256"], "Манифест штатного снимка изменился.")
            metadata = BackupManager._validate_snapshot(snapshot, environment)
            inventory = databases[DATABASE]["inventory"]
            _require(metadata["sqlite_user_version"] == inventory["user_version"]
                     and _inspect_copy(snapshot / DATABASE) == inventory,
                     "Штатный снимок и основной реестр относятся к разным состояниям.")
        yield restored, report, checksum


def _verified_report(bundle, environment, expected_sha256):
    with _verified_copy(bundle, environment=environment, expected_sha256=expected_sha256) as (_, report, checksum):
        return report, checksum


def verify(bundle: Path, *, environment: str, expected_sha256: str | None = None) -> dict:
    """Verify a sealed package by restoring into a fresh private sibling directory."""
    report, _ = _verified_report(bundle, environment, expected_sha256)
    return report


@contextmanager
def restored_copy(bundle: Path, *, environment: str, expected_sha256: str):
    """Yield (private working directory, inventory) only after checking an external digest.

    The caller must close all database connections before leaving the context.
    All changes, including SQLite sidecars, disappear on exit or interruption.
    """
    _require(isinstance(expected_sha256, str) and re.fullmatch(r"[a-fA-F0-9]{64}", expected_sha256),
             "Для репетиции требуется внешняя контрольная сумма манифеста.")
    with _verified_copy(bundle, environment=environment, expected_sha256=expected_sha256.lower()) as (path, report, _):
        yield path, report


def create(database: Path, output: Path, *, environment: str, revision: str,
           writers_stopped: bool, snapshot: Path | None = None) -> dict:
    """Seal both databases together after an offline, isolated restore rehearsal."""
    _check_environment(environment)
    _require(writers_stopped is True, "Остановите все процессы записи или используйте замороженную копию.")
    _require(re.fullmatch(r"[a-fA-F0-9]{7,64}", revision), "Укажите SHA ревизии кода.")
    _directory(database.parent)
    _directory(output.parent)
    _require(not os.path.lexists(output), "Каталог результата уже существует.")
    files = _sources(database)
    for source in (database, receipt_file_path(database)):
        _require(all(output.absolute() != source.with_name(source.name + suffix).absolute()
                     for suffix in SUFFIXES), "Каталог результата совпадает с файлом источника.")
    sizes = {name: info[3] for name, info in files.items()}
    snapshot_bytes = 0
    if snapshot is not None:
        _directory(snapshot)
        _require(not output.absolute().is_relative_to(snapshot.absolute()),
                 "Результат нельзя помещать внутрь штатного снимка.")
        metadata = BackupManager._read_snapshot_metadata(snapshot, environment)
        snapshot_bytes = sum(item["size_bytes"] for item in metadata["files"].values())
        snapshot_bytes += _file_info(snapshot / "manifest.json").st_size
    # Raw images with WAL, SQLite backup, restore, plus one database for the
    # future migration and one for the rollback journal. This is an estimate.
    required = 5 * sum(sizes.values()) + 2 * snapshot_bytes
    free = shutil.disk_usage(output.parent).free
    _require(free >= required, "Недостаточно места для копии, проверки, переноса и журнала.")
    source_free = shutil.disk_usage(database.parent).free
    report = {
        "format": FORMAT, "environment": environment, "revision": revision,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "sqlite_version": sqlite3.sqlite_version, "source_bytes": sizes,
        "source_free_bytes": source_free,
        "migration_and_journal_estimate_bytes": 2 * sum(sizes.values()),
        "source_has_estimated_reserve": source_free >= 2 * sum(sizes.values()),
        "output_free_bytes": free, "estimated_required_bytes": required,
        "snapshot_sha256": None, "databases": {},
    }
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".preflight-") as tmp:
        work = Path(tmp)
        stage = work / "package"
        stage.mkdir(mode=0o700)
        for name, (path, *_) in files.items():
            if name in (DATABASE, RECEIPTS, DATABASE + "-wal", RECEIPTS + "-wal"):
                _copy(path, work / name)
        for name in (DATABASE, RECEIPTS):
            if name in files:
                dest = stage / name
                inventory = _backup(work / name, dest)
                report["databases"][name] = {
                    "bytes": dest.stat().st_size, "sha256": _sha256(dest), "inventory": inventory,
                }
        if snapshot is not None:
            report["snapshot_sha256"] = _copy_snapshot(snapshot, stage / "snapshot", environment)
        manifest = _manifest_bytes(report)
        checksum = hashlib.sha256(manifest).hexdigest()
        _write_private(stage / MANIFEST, manifest)
        _write_private(stage / CHECKSUM, (checksum + "\n").encode())
        verify(stage, environment=environment, expected_sha256=checksum)
        _fsync_directory(stage)
        _require(files == _sources(database), "Источник изменился во время проверки.")
        _require(not os.path.lexists(output), "Каталог результата уже существует.")
        stage.rename(output)
        _fsync_directory(output.parent)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--database", type=Path, help="Остановленный реестр, включая соседние файлы")
    source.add_argument("--verify", type=Path, help="Повторно проверить существующий пакет")
    parser.add_argument("--environment", choices=("test", "prod"), required=True)
    parser.add_argument("--output", type=Path, help="Новый каталог вне штатной ротации")
    parser.add_argument("--revision", help="SHA ревизии, которой создано состояние реестра")
    parser.add_argument("--writers-stopped", action="store_true", help="Подтверждение остановки записи")
    parser.add_argument("--snapshot", type=Path, help="Штатный снимок того же состояния")
    parser.add_argument("--expected-sha256", help="Внешняя контрольная сумма preflight.json")
    args = parser.parse_args(argv)
    try:
        if args.verify is not None:
            if args.output or args.database or args.snapshot or args.revision or args.writers_stopped:
                parser.error("--verify допускает только --environment и --expected-sha256")
            report, checksum = _verified_report(args.verify, args.environment, args.expected_sha256)
        else:
            if not args.output or not args.revision or args.expected_sha256 is not None:
                parser.error("Нужны --output и --revision, --expected-sha256 только для --verify")
            report = create(args.database, args.output, environment=args.environment, revision=args.revision,
                            writers_stopped=args.writers_stopped, snapshot=args.snapshot)
            checksum = hashlib.sha256(_manifest_bytes(report)).hexdigest()
        print(json.dumps({
            "verified": True, "environment": args.environment, "sha256": checksum,
            "snapshot": report["snapshot_sha256"] is not None, "receipts": RECEIPTS in report["databases"],
        }))
        return 0
    except PreflightError as error:
        print(str(error), file=sys.stderr)
    except (OSError, sqlite3.Error, ValueError, RuntimeError, TypeError, KeyError, AttributeError,
            OverflowError, IndexError):
        # SQLite errors, JSON errors and paths may contain private data.
        print("Проверка не пройдена. Проверьте права, формат и целостность файлов.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

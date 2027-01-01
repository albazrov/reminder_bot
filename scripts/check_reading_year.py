"""Offline check of the local PNG archive. Run as python -m scripts.check_reading_year."""
import argparse
import sys
import unicodedata
from datetime import date, timedelta
from pathlib import Path

from bot.posters.reading import FILES, reading_album


def weeks(year):
    last = date(year, 12, 31)
    first = date(year, 1, 1)
    start = first - timedelta(days=first.weekday())
    number = 1
    while start <= last:
        end = min(start + timedelta(days=6), last)
        yield f"{number:02} нед {start:%d.%m}-{end:%d.%m}"
        start += timedelta(days=7)
        number += 1


def check_folder(folder):
    # macOS can return decomposed Cyrillic filenames.
    paths = {unicodedata.normalize("NFC", p.name): p for p in folder.iterdir()}
    files = {name: paths[name].read_bytes() for name in FILES if name in paths}
    reading_album(-1001234567890, files, folder.name)


def main():
    parser = argparse.ArgumentParser(description="Проверить недельные альбомы без отправки")
    parser.add_argument("year", type=int)
    parser.add_argument("root", type=Path, help="Папка png с недельными подпапками")
    args = parser.parse_args()
    if not args.root.is_dir():
        parser.error("Папка png не найдена")
    folders = list(weeks(args.year))
    failed = 0
    for name in folders:
        try:
            check_folder(args.root / name)
        except (OSError, ValueError) as exc:
            print(f"{name} — {exc}", file=sys.stderr)
            failed += 1
    print(f"Готово альбомов {len(folders) - failed} из {len(folders)}. Ошибок {failed}.")
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())

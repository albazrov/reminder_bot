"""Проверка локального пакета без токенов, сети и запуска бота."""
import argparse
import json
from datetime import date
from pathlib import Path

from .render import render


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("schedule", type=Path)
    parser.add_argument("--root", type=Path, default=Path(".runtime/posters"))
    parser.add_argument("--separate", action="store_true")
    args = parser.parse_args()
    rows = {date.fromisoformat(k): v for k, v in json.loads(args.schedule.read_text(encoding="utf-8")).items()}
    images = render(rows, args.root, separate=args.separate)
    out = args.root / "output" / min(rows).isoformat()
    out.mkdir(parents=True, exist_ok=True)
    for name, raw in images.items():
        file = out / (name + ("-separate" if args.separate else "") + ".png")
        file.write_bytes(raw)
        print(file)


if __name__ == "__main__":
    main()

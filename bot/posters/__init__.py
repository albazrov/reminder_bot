"""Афиши «Собрания». Подготовка выпуска без внешней доставки."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import PurePosixPath


DISK_BASE = "/01_СЛАЙДЫ (nbc.church)/Готовые презентации для проектора и трансляции"
MONTH_NAMES = "ЯНВАРЬ ФЕВРАЛЬ МАРТ АПРЕЛЬ МАЙ ИЮНЬ ИЮЛЬ АВГУСТ СЕНТЯБРЬ ОКТЯБРЬ НОЯБРЬ ДЕКАБРЬ".split()


def sundays(start: date, count: int):
    if start.weekday() != 6 or not 1 <= count <= 5:
        raise ValueError("Нужно от 1 до 5 воскресений, начиная с воскресенья")
    return [start + timedelta(weeks=i) for i in range(count)]


def schedule(registry, start: date, count: int = 5):
    """Используем активный источник служения, не смешиваем разные книги."""
    from ..schedule_plan import _saved_schedule_notes

    return rows_from_notes(_saved_schedule_notes(registry, "assembly"), start, count)


def rows_from_notes(notes, start, count):
    """Общая проверка данных для реестра и отдельного процесса только для чтения."""
    rows = {}
    for day in sundays(start, count):
        fields = {}
        for label, value in notes.get(day.isoformat(), []):
            key = " ".join(label.lstrip(" *").lower().split())
            if key == "2-я часть":
                key = "2я часть"
            if key not in ("причастие", "2я часть"):
                continue
            text = " ".join((value or "").lower().split())
            if text in ("нет", "-", "—"):
                text = ""
            elif key == "причастие":
                # The row itself denotes the event. The optional value names an assignee.
                text = "причастие"
            if key in fields and fields[key] != text:
                raise ValueError(f"Противоречивые данные за {day}")
            fields[key] = text
        if "2я часть" not in fields:
            raise ValueError(f"Нет записи «2я часть» за {day}")
        labels = ["причастие"] if fields.get("причастие") else []
        if fields["2я часть"] and fields["2я часть"] not in labels:
            labels.append(fields["2я часть"])
        rows[day] = ", ".join(labels)
    return rows


@dataclass(frozen=True)
class Release:
    publish_at: datetime
    count: int = 5
    lead_hours: int = 24
    weeks: int = 0

    def __post_init__(self):
        if self.publish_at.utcoffset() is None or self.lead_hours < 0:
            raise ValueError("Проверьте часовой пояс и срок предпросмотра")
        sundays(self.start, self.count)

    @property
    def prepare_at(self):
        return self.publish_at - timedelta(hours=self.lead_hours)

    @property
    def start(self):
        day = self.publish_at.date()
        return day + timedelta(days=6-day.weekday(), weeks=self.weeks)

    def disk_paths(self, folder="Служение", filename="Собрание_{начало}_{формат}.png",
                   formats=("16x9",), *, base_path=DISK_BASE):
        """Правило pptx2png для новой папки первого воскресенья."""
        folder = folder.strip().strip("/")
        if not folder or "." in folder.split("/") or "//" in folder:
            raise ValueError("Укажите конечную папку")
        month = f"{self.start:%m} {MONTH_NAMES[self.start.month - 1]} {self.start.year}"
        folder = f"{base_path.rstrip('/')}/{month}/{self.start:%d.%m.%Y}/{folder}"
        if not folder.startswith("/") or "/" in filename or not filename.endswith(".png"):
            raise ValueError("Проверьте папку и имя PNG")
        result = {}
        end = sundays(self.start, self.count)[-1]
        for kind in formats:
            if kind not in ("1x1", "16x9"):
                raise ValueError("Неизвестный формат")
            path = folder.rstrip("/") + "/" + filename
            for key, value in {"год": self.start.strftime("%Y"), "месяц": self.start.strftime("%m"),
                               "начало": self.start.isoformat(), "конец": end.isoformat(),
                               "формат": kind}.items():
                path = path.replace("{" + key + "}", value)
            if set(path).intersection("{}\\\x00") or ".." in PurePosixPath(path).parts:
                raise ValueError("Недопустимый путь или неизвестная переменная")
            if path in result.values():
                raise ValueError("Добавьте {формат} в имя файла")
            result[kind] = path
        return result


async def prepare(registry, release, root):
    """Вернуть оба PNG обработчику предпросмотра. Без записи в реестр."""
    import asyncio
    from .render import render

    rows = schedule(registry, release.start, release.count)
    return await asyncio.to_thread(render, rows, root)

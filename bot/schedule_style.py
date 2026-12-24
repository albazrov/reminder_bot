"""Оформление месячного листа из проверенной локальной копии Excel для PNG."""
from __future__ import annotations

import logging
import os
import re
import stat
from collections.abc import Sequence
from colorsys import hls_to_rgb, rgb_to_hls
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date
from xml.etree import ElementTree
from zipfile import ZipFile

from .backup import BACKUP_BASE, environment_name
from .config import PROJECT_DIR, backup_directory
from .excel_parser import (
    _MAIN_NS, _cell_date, _clean, _find_sheet, _load_workbook,
    _rows_before_comments, _schedule_sheet_name,
)
from .secure_fs import open_private_directory
from .services import ScheduleColumn, normalized_name


_LOG = logging.getLogger(__name__)
_MAX_FILE_BYTES = 8 * 1024 * 1024
_MAX_UNPACKED_BYTES = 32 * 1024 * 1024
_MAX_ROWS = 1024
_MAX_COLUMNS = 128


@dataclass(frozen=True)
class CellStyle:
    fill: str = "#FFFFFF"
    color: str = "#000000"
    size: float = 11.0
    bold: bool = False
    italic: bool = False
    align: str = "left"
    width: float | None = None
    height: float | None = None
    vertical: str = "bottom"


@dataclass
class ColumnStyle:
    header: CellStyle
    dates: dict[date, CellStyle] = field(default_factory=dict)
    rows: dict[date, list[tuple[CellStyle, ...]]] = field(default_factory=dict)
    periods: dict[date, date] = field(default_factory=dict)
    accents: dict[str, str] = field(default_factory=dict)
    task_rows: dict[tuple[date, str], list[tuple[CellStyle, ...]]] = field(default_factory=dict)

    def matching_date(self, day: date) -> date | None:
        if day in self.dates:
            return day
        for start, end in self.periods.items():
            if start <= day <= end:
                return start
        week = day.isocalendar()[:2]
        matches = [start for start in self.periods if start.isocalendar()[:2] == week]
        return matches[0] if len(matches) == 1 else None


def _open_schedule(environment):
    directory = (backup_directory() or BACKUP_BASE) / environment
    directory_fd = open_private_directory(directory)
    try:
        fd = os.open(
            "latest-schedule.xlsx", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory_fd,
        )
    finally:
        os.close(directory_fd)
    return os.fdopen(fd, "rb")


def _size(value):
    if value is not None and 0 < float(value) <= 1000:
        return float(value)
    return None


def _dimensions(sheet):
    """ReadOnlyWorksheet не предоставляет row_dimensions и column_dimensions."""
    widths, heights = {}, {}
    with sheet._get_source() as source:
        for _, tag in ElementTree.iterparse(source):
            if tag.tag == f"{{{_MAIN_NS}}}col" and "width" in tag.attrib:
                first, last = int(tag.get("min")), int(tag.get("max"))
                for column in range(max(first, 1), min(last, _MAX_COLUMNS) + 1):
                    widths[column] = _size(tag.get("width"))
            elif tag.tag == f"{{{_MAIN_NS}}}row":
                index = int(tag.get("r", "0"))
                if index > _MAX_ROWS:
                    break
                if "ht" in tag.attrib:
                    heights[index] = _size(tag.get("ht"))
            tag.clear()
    return widths, heights


def _theme_colors(workbook) -> dict[int, str]:
    if not workbook.loaded_theme:
        return {}
    scheme = ElementTree.fromstring(workbook.loaded_theme).find(".//{*}clrScheme")
    if scheme is None:
        return {}
    names = ("lt1", "dk1", "lt2", "dk2", "accent1", "accent2", "accent3",
             "accent4", "accent5", "accent6", "hlink", "folHlink")
    result = {}
    for index, name in enumerate(names):
        color = scheme.find(f"{{*}}{name}/*")
        if color is not None:
            result[index] = color.get("lastClr") or color.get("val", "")
    return result


def _color(color, theme, indexed, default):
    if color is None:
        return default
    if color.type == "rgb":
        value = color.rgb
    elif color.type == "theme":
        value = theme.get(color.theme, "")
    elif color.type == "indexed" and 0 <= color.indexed < len(indexed):
        value = indexed[color.indexed]
    else:
        return default
    rgb = value[-6:].upper()
    if not re.fullmatch("[0-9A-F]{6}", rgb):
        return default
    if color.tint:
        h, light, s = rgb_to_hls(*(channel / 255 for channel in bytes.fromhex(rgb)))
        light += color.tint * (1 - light if color.tint > 0 else light)
        rgb = "".join(f"{round(channel * 255):02X}" for channel in hls_to_rgb(h, light, s))
    return "#" + rgb


def _date_range(value, month):
    if isinstance(value, str):
        parts = re.split(r"[-–—]", value, maxsplit=1)
        if len(parts) == 2:
            start, end = (_cell_date(part, month.year, month.month) for part in parts)
            if start and end and start <= end:
                return start, end
    return _cell_date(value, month.year, month.month), None


def _read_styles(workbook, month, columns, task_names):
    sheet, _ = _find_sheet(workbook, _schedule_sheet_name(month))
    if sheet is None:
        return None
    rows = sheet.iter_rows(max_row=_MAX_ROWS, max_col=_MAX_COLUMNS)
    header = next(rows, ())
    headers = {
        index: normalized_name(_clean(cell.value))
        for index, cell in enumerate(header) if _clean(cell.value)
    }
    matches = {}
    for position, column in enumerate(columns):
        names = {normalized_name(name) for name in column.headers}
        starts = [index for index, name in headers.items() if name in names]
        if len(starts) != 1:
            continue
        start = starts[0]
        if column.layout == "pairs" and (start + 1 in headers or start + 1 >= len(header)):
            continue
        matches[position] = start
    if not matches:
        return None

    widths, heights = _dimensions(sheet)
    theme = _theme_colors(workbook)
    base = workbook._fonts[0]

    def style(cell, row, column):
        font = cell.font or base
        align = cell.alignment
        fill = cell.fill
        solid = getattr(fill, "patternType", None) == "solid"
        return CellStyle(
            fill=_color(fill.fgColor if solid else None, theme, workbook._colors, "#FFFFFF"),
            color=_color(font.color, theme, workbook._colors, "#000000"),
            size=_size(font.sz) or _size(base.sz) or 11,
            bold=bool(font.bold), italic=bool(font.italic),
            align=align.horizontal if align and align.horizontal in ("center", "right") else "left",
            width=widths.get(column + 1), height=heights.get(row),
            vertical=align.vertical if align and align.vertical in ("top", "center") else "bottom",
        )

    styles = {
        position: ColumnStyle(style(header[start], 1, start))
        for position, start in matches.items()
    }
    current = {}
    labels = {}
    for number, row in enumerate(rows, 2):
        if not _rows_before_comments([tuple(cell.value for cell in row)]):
            break
        for position, start in matches.items():
            group = styles[position]
            day, end = _date_range(row[start].value, month)
            if day is not None:
                labels.pop(position, None)
                current[position] = day
                group.dates[day] = style(row[start], number, start)
                group.rows.setdefault(day, [])
                if end:
                    group.periods[day] = end
                continue
            if position not in current:
                continue
            span = 2 if columns[position].layout == "pairs" else 1
            cells = row[start:start + span]
            if any(_clean(cell.value) for cell in cells):
                row_styles = tuple(style(cell, number, start + offset) for offset, cell in enumerate(cells))
                group.rows[current[position]].append(row_styles)
                if task_names and span == 2:
                    label = normalized_name(_clean(cells[0].value))
                    if label:
                        labels[position] = label if label in task_names else None
                    if labels.get(position):
                        group.task_rows.setdefault((current[position], labels[position]), []).append(row_styles)
                    if label in task_names and row_styles[0].fill != "#FFFFFF":
                        group.accents.setdefault(label, row_styles[0].fill)
    return tuple(styles.get(position) for position in range(len(columns)))


def load_schedule_style(
    month: date, columns: Sequence[ScheduleColumn], *, task_names=frozenset(),
) -> tuple[ColumnStyle | None, ...] | None:
    """Возвращает только оформление в порядке колонок бота, без значений ячеек."""
    try:
        environment = environment_name(PROJECT_DIR)
    except RuntimeError:
        # У локальной разработки может не быть окружения резервных копий.
        return None
    try:
        with _open_schedule(environment) as source:
            info = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or info.st_mode & 0o077
                or info.st_size > _MAX_FILE_BYTES
            ):
                return None
            with ZipFile(source) as archive:
                if sum(item.file_size for item in archive.infolist()) > _MAX_UNPACKED_BYTES:
                    return None
            with closing(_load_workbook(source, _LOG)) as workbook:
                return _read_styles(workbook, month, columns, task_names)
    except FileNotFoundError:
        return None
    except Exception as exc:
        # Не записываем в журнал сообщения парсера со значениями ячеек.
        _LOG.warning("Оформление Excel для PNG недоступно (%s)", type(exc).__name__)
        return None


def editor_accents(registry, service_id, month, roles):
    """Only return colours for the editor's known task names."""
    from .schedule_plan import _columns

    columns = _columns(registry, service_id)
    styles = load_schedule_style(date.fromisoformat(month + "-01"), columns,
                                 task_names={normalized_name(role["name"]) for role in roles})
    if not styles:
        return
    primary = next((style for column, style in zip(columns, styles) if not column.task), None)
    dedicated = {normalized_name(column.task): style for column, style in zip(columns, styles)
                 if column.task}
    for role in roles:
        name = normalized_name(role["name"])
        style = dedicated.get(name, primary)
        if style is None:
            continue
        colour = style.accents.get(name, style.header.fill)
        if colour != "#FFFFFF":
            role["color"] = colour

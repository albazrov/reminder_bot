"""PNG-таблица месячного графика с оформлением листа расписания."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from functools import lru_cache, partial
from io import BytesIO
from itertools import groupby
from math import ceil
from operator import itemgetter

from PIL import Image, ImageDraw, ImageFont

from .config import SCHEDULE_PNG_FONTS, schedule_png_font
from .schedule_style import CellStyle


_PADDING = 12
_MARGIN = 20
_MAX_COLUMN_WIDTH = 340
_DEFAULT_ASSIGNMENT_STYLE = CellStyle(size=12, vertical="center")

# Regular, bold, italic, bold italic. Only these filenames reach Pillow.
_FONT_FILES = {
    "Arimo": ("Arimo-Regular.ttf", "Arimo-Bold.ttf", "Arimo-Italic.ttf", "Arimo-BoldItalic.ttf"),
    "DejaVu Sans": ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans-Oblique.ttf",
                    "DejaVuSans-BoldOblique.ttf"),
    "Arial": ("Arial.ttf", "Arial Bold.ttf", "Arial Italic.ttf", "Arial Bold Italic.ttf"),
    "Liberation Sans": ("LiberationSans-Regular.ttf", "LiberationSans-Bold.ttf",
                        "LiberationSans-Italic.ttf", "LiberationSans-BoldItalic.ttf"),
}


def max_image_png(png: bytes) -> bytes:
    with Image.open(BytesIO(png)) as image:
        if max(image.size) <= 7680:
            return png
        image.thumbnail((7680, 7680), Image.Resampling.LANCZOS)
        with BytesIO() as output:
            image.save(output, format="PNG")
            return output.getvalue()


def fits_telegram_photo(png: bytes) -> bool:
    if len(png) > 10_000_000:
        return False
    with Image.open(BytesIO(png)) as image:
        width, height = image.size
    return width + height <= 10_000 and max(width, height) <= 20 * min(width, height)


@lru_cache(maxsize=96)
def _font(size: int, bold: bool = False, italic: bool = False, *,
          family: str = "Arimo") -> ImageFont.FreeTypeFont:
    """Keep the same family even when an individual face is missing."""
    regular, heavy, slanted, both = _FONT_FILES[family]
    if bold and italic:
        candidates = both, heavy, slanted, regular
    elif bold:
        candidates = heavy, regular, both, slanted
    elif italic:
        candidates = slanted, regular, both, heavy
    else:
        candidates = regular, heavy, slanted, both
    for candidate in candidates:
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    raise OSError(f"Недоступен шрифт {family}.")


@lru_cache(maxsize=len(SCHEDULE_PNG_FONTS))
def _font_family(preferred: str) -> str:
    for family in dict.fromkeys((preferred, *SCHEDULE_PNG_FONTS)):
        try:
            _font(27, family=family)
            return family
        except OSError:
            continue
    raise OSError("Для графика PNG установите Arimo (fonts-croscore) или DejaVu Sans.")


def _style_rows(styles, days, spans, blocks, row_days=None, row_tasks=None):
    task_dates = [{day for day, _ in col.task_rows} if col else set() for col in styles]
    yield [col.header if col else None for col in styles]
    for block, (moments, (_, assignments)) in enumerate(zip(days, blocks)):
        keys = [col.matching_date(day) if col else None for col, day in zip(styles, moments)]
        yield [col.dates.get(key) if col else None for col, key in zip(styles, keys)]
        offsets = [{} for _ in styles]
        for index in range(len(assignments)):
            cells = []
            for pos, (col, key, span) in enumerate(zip(styles, keys, spans)):
                # None marks a separate task caption, not an assignment.
                caption = False
                if col and row_days and index < len(row_days[block][pos]):
                    moment = row_days[block][pos][index]
                    caption = moment is None
                    if not caption:
                        key = col.matching_date(moment) or key
                rows = col.rows.get(key) if col else None
                if col and row_tasks and index < len(row_tasks[block][pos]):
                    task_key = (key, row_tasks[block][pos][index])
                    if key in task_dates[pos]:
                        rows = col.task_rows.get(task_key)
                        key = task_key
                if not rows:
                    cells.extend([None] * span)
                    continue
                offset = offsets[pos].get(key, 0)
                if not caption:
                    offsets[pos][key] = offset + 1
                row = rows[min(offset, len(rows) - 1)]
                if caption:
                    cells.extend(row[:span] if len(row) >= span else [None] * span)
                else:
                    cells.extend(row[-span:] if len(row) >= span else [None] * span)
            yield cells


def _assignment_styles(values, spans, styles, days, index):
    """Apply the schedule's typography to each task/name group independently."""
    start = 0
    for pos, span in enumerate(spans):
        note = values[start].lstrip().startswith("*")
        # A separate caption in a single column has no assignment date.
        caption = days and index < len(days[pos]) and days[pos][index] is None
        for offset in range(span):
            style = styles[start + offset] or _DEFAULT_ASSIGNMENT_STYLE
            label = offset == 0 and (span == 2 or caption or note)
            yield replace(
                style, align="right" if label else "center",
                bold=not note, italic=note, color="#FF0000" if note else style.color,
            )
        start += span


def _wrap(text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in text.split("\n"):
        remaining = paragraph.strip()
        while len(remaining) > 1 and font.getlength(remaining) > width:
            stop = next(
                end - 1 for end in range(2, len(remaining) + 1)
                if font.getlength(remaining[:end]) > width
            )
            separator = remaining.rfind(" ", 0, stop + 1)
            if separator > 0:
                stop = separator
            lines.append(remaining[:stop])
            remaining = remaining[stop:].lstrip()
        lines.append(remaining)
    return lines


def render_month_png(
    title: str,
    columns: Sequence[tuple[str, int]],
    blocks: Sequence[tuple[Sequence[str], Sequence[Sequence[str]]]],
    *,
    double_assignment_rows: bool = False,
    fit_dates_on_one_line: bool = False,
    week_numbers: Sequence[int] | None = None,
    styles=None, style_days=None, row_days=None, row_tasks=None,
) -> bytes:
    """Render headings and week blocks.

    Each heading spans one or more body columns. Each block contains one date
    label per heading and rows with one value per body column.
    For a single date-and-name column, consecutive blocks with the same week
    label share a cell in a separate column.
    """
    spans = [span for _, span in columns]
    if not spans or any(span < 1 for span in spans):
        raise ValueError("У графика должны быть колонки.")
    if week_numbers is not None and (spans != [1] or len(week_numbers) != len(blocks)):
        raise ValueError("Номер недели нужен для каждого блока графика с одной колонкой.")
    count = sum(spans)
    load_font = partial(_font, family=_font_family(schedule_png_font()))

    def styled_font(style, size=None):
        if style is None:
            return load_font(size or 30, True)
        pixels = size or max(12, min(48, round(style.size * 2.25)))
        return load_font(pixels, style.bold, style.italic)

    week_width = 0
    if week_numbers:
        week_font = load_font(23, True)
        week_suffix_font = load_font(17, True)
        week_width = ceil(max(
            max(week_font.getlength(f"{week:02d}") for week in week_numbers),
            week_suffix_font.getlength("нед"),
        )) + 2 * _PADDING
    sheet = _style_rows(styles, style_days, spans, blocks, row_days, row_tasks) if styles else iter(())
    empty_heading = [None] * len(spans)
    rows = [([title for title, _ in columns], spans, "#D9EAD3", next(sheet, empty_heading))]
    for block, (dates, assignments) in enumerate(blocks):
        if len(dates) != len(spans) or any(len(row) != count for row in assignments):
            raise ValueError("Число ячеек не совпадает с колонками графика.")
        rows.append((dates, spans, "#FFF2CC", next(sheet, empty_heading)))
        days = row_days[block] if row_days else None
        for index, row in enumerate(assignments):
            cells = list(_assignment_styles(row, spans, next(sheet, [None] * count), days, index))
            rows.append((row, [1] * count, "#FFFFFF", cells))

    widths = [2 * _PADDING + 1] * count
    for row_index, (values, row_spans, _, cell_styles) in enumerate(rows):
        merged_width = week_width if row_index == 0 else 0
        start = 0
        for value, span, style in zip(values, row_spans, cell_styles):
            font = styled_font(style)
            required = ceil(max(map(font.getlength, value.split("\n")))) + 2 * _PADDING
            if style and style.width and span == 1:
                required = max(required, ceil(style.width * 14))
            current = sum(widths[start:start + span]) + merged_width
            missing = min(span * _MAX_COLUMN_WIDTH + merged_width, required) - current
            if missing > 0:
                for index in range(start, start + span):
                    increase = min(ceil(missing / (start + span - index)), _MAX_COLUMN_WIDTH - widths[index])
                    widths[index] += increase
                    missing -= increase
            start += span

    layout = []
    for row_index, (values, row_spans, fill, cell_styles) in enumerate(rows):
        merged_width = week_width if row_index == 0 else 0
        start = height = 0
        cells = []
        for value, span, style in zip(values, row_spans, cell_styles):
            width = sum(widths[start:start + span]) + merged_width
            available = width - 2 * _PADDING
            cell_font = styled_font(style)
            if fit_dates_on_one_line and fill == "#FFF2CC":
                value = " ".join(value.splitlines())
                while cell_font.size > 1 and cell_font.getlength(value) > available:
                    cell_font = styled_font(style, cell_font.size - 1)
                lines = [value]
            else:
                lines = _wrap(value, cell_font, available)
            cells.append((width, lines, cell_font, style))
            line_height = sum(cell_font.getmetrics()) + 2
            height = max(height, len(lines) * line_height + _PADDING,
                         min(160, ceil(style.height * 2.25)) if style and style.height else 0)
            start += span
        if double_assignment_rows and fill == "#FFFFFF":
            height *= 2
        layout.append((cells, fill, height))

    title_font = load_font(32, True)
    width = max(sum(widths) + week_width, ceil(title_font.getlength(title)))
    header = sum(title_font.getmetrics()) + _MARGIN
    image_size = (width + 2 * _MARGIN, header + sum(row[-1] for row in layout) + 2 * _MARGIN)
    if image_size[0] * image_size[1] > 24_000_000:
        raise ValueError("Слишком большой график PNG.")
    image = Image.new("RGB", image_size, "white")
    draw = ImageDraw.Draw(image)
    draw.text((_MARGIN, _MARGIN), title, font=title_font, fill="black", anchor="lt")
    y = _MARGIN + header
    for row_index, (cells, fill, height) in enumerate(layout):
        x = _MARGIN + (week_width if row_index else 0)
        for cell_width, lines, face, style in cells:
            draw.rectangle((x, y, x + cell_width, y + height),
                           fill=style.fill if style else fill, outline="black", width=2)
            line_height = sum(face.getmetrics()) + 2
            slack = height - len(lines) * line_height
            vertical = style.vertical if style else "center"
            offset = {"top": _PADDING // 2, "bottom": slack - _PADDING // 2}.get(vertical, slack // 2)
            text_y = y + offset
            align = style.align if style else "center"
            anchor, dx = {"center": ("mt", cell_width // 2),
                          "right": ("rt", cell_width - _PADDING)}.get(align, ("lt", _PADDING))
            for line in lines:
                draw.text((x + dx, text_y), line, font=face,
                          fill=style.color if style else "black", anchor=anchor)
                text_y += line_height
            x += cell_width
        y += height
    if week_numbers:
        row_index = 1
        y = _MARGIN + header + layout[0][-1]
        number_height = sum(week_font.getmetrics())
        badge_height = number_height + sum(week_suffix_font.getmetrics())
        text_x = _MARGIN + week_width // 2
        for week, grouped in groupby(zip(week_numbers, blocks), key=itemgetter(0)):
            row_count = sum(1 + len(assignments) for _, (_, assignments) in grouped)
            height = sum(row[-1] for row in layout[row_index:row_index + row_count])
            draw.rectangle(
                (_MARGIN, y, _MARGIN + week_width, y + height),
                fill="#FFF2CC", outline="black", width=2,
            )
            text_y = y + (height - badge_height) // 2
            draw.text((text_x, text_y), f"{week:02d}", font=week_font, fill="black", anchor="mt")
            draw.text((text_x, text_y + number_height), "нед", font=week_suffix_font,
                      fill="black", anchor="mt")
            row_index += row_count
            y += height
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()

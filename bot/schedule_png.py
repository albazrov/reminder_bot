"""PNG-таблица месячного графика с оформлением листа расписания."""
from __future__ import annotations

from collections.abc import Sequence
from io import BytesIO
from math import ceil

from PIL import Image, ImageDraw, ImageFont


_PADDING = 12
_MARGIN = 20
_MAX_COLUMN_WIDTH = 340


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    candidates = (
        ("DejaVuSans-Bold.ttf", "Arial Bold.ttf") if bold
        else ("DejaVuSans.ttf", "Arial.ttf")
    )
    for candidate in candidates:
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    raise OSError("Для графика PNG нужен кириллический шрифт DejaVu Sans или Arial.")


def _wrap(text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in text.split("\n"):
        remaining = paragraph.strip()
        while font.getlength(remaining) > width:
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
) -> bytes:
    """Render headings and week blocks.

    Each heading spans one or more body columns. Each block contains one date
    label per heading and rows with one value per body column.
    """
    spans = [span for _, span in columns]
    if not spans or any(span < 1 for span in spans):
        raise ValueError("У графика должны быть колонки.")
    count = sum(spans)
    normal, bold = _font(27), _font(30, True)
    rows = [([title for title, _ in columns], spans, bold, "#D9EAD3")]
    for dates, assignments in blocks:
        if len(dates) != len(spans) or any(len(row) != count for row in assignments):
            raise ValueError("Число ячеек не совпадает с колонками графика.")
        rows.append((dates, spans, bold, "#FFF2CC"))
        rows.extend((row, [1] * count, normal, "#FFFFFF") for row in assignments)

    widths = [2 * _PADDING + 1] * count
    for values, row_spans, face, _ in rows:
        start = 0
        for value, span in zip(values, row_spans):
            required = ceil(max(map(face.getlength, value.split("\n")))) + 2 * _PADDING
            current = sum(widths[start:start + span])
            missing = min(span * _MAX_COLUMN_WIDTH, required) - current
            if missing > 0:
                for index in range(start, start + span):
                    increase = min(ceil(missing / (start + span - index)), _MAX_COLUMN_WIDTH - widths[index])
                    widths[index] += increase
                    missing -= increase
            start += span

    layout = []
    for values, row_spans, face, fill in rows:
        start = 0
        cells = []
        centered = fill != "#FFFFFF"
        line_height = sum(face.getmetrics()) + 2
        for value, span in zip(values, row_spans):
            width = sum(widths[start:start + span])
            available = width - 2 * _PADDING
            cell_font = face
            if fit_dates_on_one_line and fill == "#FFF2CC":
                value = " ".join(value.splitlines())
                while cell_font.size > 1 and cell_font.getlength(value) > available:
                    cell_font = _font(cell_font.size - 1, bold=True)
                lines = [value]
            else:
                lines = _wrap(value, face, available)
            cells.append((width, lines, cell_font))
            start += span
        height = max(len(lines) for _, lines, _ in cells) * line_height + _PADDING
        if double_assignment_rows and not centered:
            height *= 2
        layout.append((cells, fill, centered, height))

    title_font = _font(32, True)
    width = max(sum(widths), ceil(title_font.getlength(title)))
    header = sum(title_font.getmetrics()) + _MARGIN
    image = Image.new("RGB", (width + 2 * _MARGIN, header + sum(
        row[-1] for row in layout
    ) + 2 * _MARGIN), "white")
    draw = ImageDraw.Draw(image)
    draw.text((_MARGIN, _MARGIN), title, font=title_font, fill="black", anchor="lt")
    y = _MARGIN + header
    for cells, fill, centered, height in layout:
        x = _MARGIN
        for cell_width, lines, face in cells:
            draw.rectangle((x, y, x + cell_width, y + height), fill=fill, outline="black", width=2)
            line_height = sum(face.getmetrics()) + 2
            text_y = y + (height - len(lines) * line_height) // 2
            for line in lines:
                text_x = x + (cell_width // 2 if centered else _PADDING)
                draw.text((text_x, text_y), line, font=face, fill="black",
                          anchor="mt" if centered else "lt")
                text_y += line_height
            x += cell_width
        y += height
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()

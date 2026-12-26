import unittest
from datetime import date
from unittest.mock import patch

from PIL import ImageDraw

from bot.schedule_png import _font, _font_family, render_month_png
from bot.schedule_style import CellStyle, ColumnStyle


class PngAlignmentTests(unittest.TestCase):
    def render(self, columns, rows, **kwargs):
        dates = ["03.01"] * len(columns)
        with (
            patch("bot.schedule_png.schedule_png_font", return_value="Arimo"),
            patch.object(ImageDraw.ImageDraw, "text", autospec=True, side_effect=ImageDraw.ImageDraw.text) as draw,
        ):
            render_month_png("ЯНВАРЬ", columns, [(dates, rows)], **kwargs)
        return {call.args[2]: call.kwargs for call in draw.call_args_list}

    def assert_cell(self, cell, anchor, *, note=False, size=27, color="#000000"):
        self.assertEqual(cell["anchor"], anchor)
        self.assertEqual(cell["fill"], "#FF0000" if note else color)
        expected = _font(size, not note, note, family=_font_family("Arimo"))
        self.assertIs(cell["font"], expected)

    def test_note_style_is_limited_to_its_pair(self):
        cells = self.render(
            [("ЗАЛ", 2), ("СОБРАНИЕ", 2), ("СЛАЙДЫ", 1)],
            [["Старший", "Павел", "* Начало", "10:00", "Анна"],
             ["", "Олег", "Ведущий", "Иван", "Вера"]],
        )
        self.assert_cell(cells["* Начало"], "rt", note=True)
        self.assert_cell(cells["10:00"], "mt", note=True)
        for task in ("Старший", "Ведущий"):
            self.assert_cell(cells[task], "rt")
        for name in ("Павел", "Анна", "Олег", "Иван", "Вера"):
            self.assert_cell(cells[name], "mt")

    def test_excel_cannot_override_alignment_weight_or_note_color(self):
        day = date(2027, 1, 3)
        normal = CellStyle(align="left", italic=True, size=10, color="#008800")
        heavy = CellStyle(align="right", bold=True, size=12, color="#223344")
        column = ColumnStyle(heavy, {day: normal}, {day: [(normal, normal), (heavy, heavy)]})
        cells = self.render(
            [("СОБРАНИЕ", 2)], [["Проповедь", "Иван"], ["* 2-я часть", "нет"]],
            styles=[column], style_days=[[day]],
        )
        self.assert_cell(cells["Проповедь"], "rt", size=22, color="#008800")
        self.assert_cell(cells["Иван"], "mt", size=22, color="#008800")
        self.assert_cell(cells["* 2-я часть"], "rt", note=True)
        self.assert_cell(cells["нет"], "mt", note=True)
        self.assertEqual(cells["СОБРАНИЕ"]["anchor"], "rt")
        self.assertEqual(cells["03.01"]["anchor"], "lt")

    def test_single_column_distinguishes_task_caption_from_name(self):
        day = date(2027, 1, 3)
        cells = self.render(
            [("КНИГИ", 1)], [["Заказ"], ["Иван"]], row_days=[[[None, day]]],
        )
        self.assert_cell(cells["Заказ"], "rt")
        self.assert_cell(cells["Иван"], "mt")

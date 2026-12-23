import unittest
from io import BytesIO
from unittest.mock import patch

from PIL import Image, ImageDraw

from bot.schedule_png import fits_telegram_photo, render_month_png


class SchedulePngTest(unittest.TestCase):
    def test_photo_limits_include_dimensions_ratio_and_size(self):
        for size, accepted in (
            ((500, 9_500), True), ((500, 9_501), False),
            ((200, 4_000), True), ((200, 4_001), False),
        ):
            with self.subTest(size=size):
                buffer = BytesIO()
                Image.new("1", size).save(buffer, format="PNG")
                self.assertEqual(fits_telegram_photo(buffer.getvalue()), accepted)
        buffer = BytesIO()
        Image.new("1", (200, 200)).save(buffer, format="PNG")
        png = buffer.getvalue()
        self.assertTrue(fits_telegram_photo(png.ljust(10_000_000, b"\0")))
        self.assertFalse(fits_telegram_photo(png.ljust(10_000_001, b"\0")))

    def test_week_column_merges_date_blocks_and_centers_the_heading(self):
        labels = []
        draw_text = ImageDraw.ImageDraw.text

        def capture(draw, position, text, **kwargs):
            labels.append((text, position))
            return draw_text(draw, position, text, **kwargs)

        with patch.object(ImageDraw.ImageDraw, "text", capture):
            png = render_month_png(
                "ДЕКАБРЬ 2026", [("УБОРКА В ОФИСЕ", 1)],
                [(["30 нояб. – 6 дек."], [["Анна"]]),
                 (["5 дек."], [["Борис"]]), (["7–13 дек."], [["Вера"]])],
                week_numbers=[49, 49, 1],
            )
        self.assertEqual([label for label, _ in labels].count("49"), 1)
        positions = dict(labels)
        self.assertIn("01", positions)
        week_x, week_y = positions["49"]
        first_date_x, first_date_y = positions["30 нояб. – 6 дек."]
        self.assertLess(week_x, first_date_x)
        self.assertLess(first_date_y, week_y)
        self.assertLess(week_y, positions["5 дек."][1])
        first_suffix_x, first_suffix_y = next(position for label, position in labels if label == "нед")
        self.assertEqual(first_suffix_x, week_x)
        self.assertGreater(first_suffix_y, week_y)
        with Image.open(BytesIO(png)) as image:
            self.assertEqual(positions["УБОРКА В ОФИСЕ"][0], image.width // 2)

    def test_date_stays_on_one_line_and_assignment_row_doubles(self):
        calls = []
        draw_text = ImageDraw.ImageDraw.text

        def capture(draw, position, text, **kwargs):
            calls.append((text, kwargs["font"]))
            return draw_text(draw, position, text, **kwargs)

        period = "понедельник 30.11 — воскресенье 06.12"
        columns = [("УБОРКА В ОФИСЕ", 1)]
        blocks = [([period], [["Анна"]])]
        with patch.object(ImageDraw.ImageDraw, "text", capture):
            one_line = render_month_png("ДЕКАБРЬ 2026", columns, blocks, fit_dates_on_one_line=True)
        font, = [font for text, font in calls if text == period]
        self.assertLess(font.size, 30)
        self.assertLessEqual(font.getlength(period), 316)

        doubled = render_month_png(
            "ДЕКАБРЬ 2026", columns, blocks,
            fit_dates_on_one_line=True, double_assignment_rows=True,
        )
        header_only = render_month_png(
            "ДЕКАБРЬ 2026", columns, [([period], [])], fit_dates_on_one_line=True,
        )
        with (
            Image.open(BytesIO(doubled)) as tall,
            Image.open(BytesIO(one_line)) as normal,
            Image.open(BytesIO(header_only)) as header,
        ):
            self.assertEqual(tall.width, normal.width)
            self.assertGreater(normal.height, header.height)
            self.assertEqual(tall.height - header.height, 2 * (normal.height - header.height))

    def test_columns_grow_to_fit_and_long_values_wrap(self):
        def image_size(name):
            png = render_month_png(
                "НОЯБРЬ 2026",
                [("ЗВУК", 2), ("СПЕВКА", 1)],
                [(["1 ноября", "28 октября"], [["Звук", name, "Иван"]])],
            )
            with Image.open(BytesIO(png)) as image:
                self.assertEqual(image.format, "PNG")
                colors = {color for _, color in image.getcolors(100_000)}
                self.assertIn((217, 234, 211), colors)
                self.assertIn((255, 242, 204), colors)
                return image.size

        short_width, short_height = image_size("Анна")
        full_width, full_height = image_size("Александра")
        long_width, long_height = image_size("Александра " * 12)
        self.assertLess(short_width, full_width)
        self.assertEqual(short_height, full_height)
        self.assertLess(full_width, long_width)
        self.assertGreater(long_height, full_height)


class SpreadsheetPngTests(unittest.TestCase):
    def setUp(self):
        from bot.schedule_png import _font, _font_family
        for cached in (_font, _font_family):
            cached.cache_clear()
            self.addCleanup(cached.cache_clear)

    def test_arimo_first_for_all_variants(self):
        from bot.schedule_png import _font
        with patch("bot.schedule_png.ImageFont.truetype") as load:
            for bold, italic, variant in ((False, False, "Regular"), (True, False, "Bold"),
                                          (False, True, "Italic"), (True, True, "BoldItalic")):
                _font(23, bold, italic)
                load.assert_called_with(f"Arimo-{variant}.ttf", 23)

    def test_style_for_date_and_replacement_keeps_current_data(self):
        from datetime import date
        from bot.schedule_style import CellStyle, ColumnStyle

        day = date(2026, 12, 27)
        column = ColumnStyle(
            CellStyle(fill="#123456", bold=True, size=18, align="center"),
            {day: CellStyle(fill="#FFCCCC", size=12, align="center")},
            {day: [(CellStyle(), CellStyle(size=10, color="#008800", align="right"))]},
        )
        calls = {}
        original = ImageDraw.ImageDraw.text

        def capture(draw, position, text, **kwargs):
            calls[text] = kwargs
            return original(draw, position, text, **kwargs)

        with patch.object(ImageDraw.ImageDraw, "text", capture):
            png = render_month_png("ДЕКАБРЬ", [("ЗАЛ", 2)], [(["27.12"], [["Задача", "Замена"]])],
                                   styles=[column], style_days=[[day]])
        self.assertEqual(calls["Замена"]["anchor"], "rt")
        self.assertEqual(calls["Замена"]["fill"], "#008800")
        self.assertGreater(calls["ЗАЛ"]["font"].size, calls["27.12"]["font"].size)
        self.assertGreater(calls["27.12"]["font"].size, calls["Замена"]["font"].size)
        with Image.open(BytesIO(png)) as image:
            colors = {color for _, color in image.getcolors(100_000)}
            self.assertIn((18, 52, 86), colors)
            self.assertIn((255, 204, 204), colors)

    def test_missing_arimo_keeps_italic_in_fallback(self):
        from bot.schedule_png import _font, _font_family

        def available(filename, size):
            if filename.startswith("Arimo-"):
                raise OSError()
            return filename

        with patch("bot.schedule_png.ImageFont.truetype", side_effect=available):
            family = _font_family("Arimo")
            self.assertEqual(family, "DejaVu Sans")
            self.assertEqual(_font(22, True, True, family=family), "DejaVuSans-BoldOblique.ttf")

    def test_configured_family_is_used_across_png_even_if_faces_are_missing(self):
        from datetime import date
        from bot.schedule_png import _font, _font_family
        from bot.schedule_style import CellStyle, ColumnStyle

        # Use a locally available font to exercise actual layout and drawing.
        local = _font(27, family=_font_family("Arimo"))
        _font.cache_clear()
        _font_family.cache_clear()
        day = date(2026, 12, 27)
        italic = CellStyle(italic=True)
        style = ColumnStyle(italic, {day: CellStyle(bold=True)}, {day: [(italic,)]})
        attempted = []

        def regular_only(filename, size):
            attempted.append(filename)
            if filename != "LiberationSans-Regular.ttf":
                raise OSError()
            return local.font_variant(size=size)

        with (
            patch("bot.schedule_png.schedule_png_font", return_value="Liberation Sans") as setting,
            patch("bot.schedule_png.ImageFont.truetype", side_effect=regular_only),
        ):
            png = render_month_png(
                "ДЕКАБРЬ", [("КНИГИ", 1)], [(["Очень длинный период " * 3], [["Имя"]])],
                week_numbers=[52], fit_dates_on_one_line=True,
                styles=[style], style_days=[[day]],
            )
        setting.assert_called_once_with()
        self.assertTrue(all(name.startswith("LiberationSans-") for name in attempted))
        self.assertIn("LiberationSans-Italic.ttf", attempted)
        self.assertIn("LiberationSans-Bold.ttf", attempted)
        with Image.open(BytesIO(png)) as image:
            image.verify()

    def test_family_cache_is_separate_for_each_setting_and_size(self):
        from bot.schedule_png import _font, _font_family
        with patch("bot.schedule_png.ImageFont.truetype", side_effect=lambda name, size: name):
            for name, file in (("Arial", "Arial.ttf"), ("Arimo", "Arimo-Regular.ttf"),
                               ("Liberation Sans", "LiberationSans-Regular.ttf"),
                               ("DejaVu Sans", "DejaVuSans.ttf")):
                with self.subTest(name=name):
                    self.assertEqual(_font(27, family=_font_family(name)), file)

    def test_no_supported_font_raises_readable_error(self):
        with patch("bot.schedule_png.ImageFont.truetype", side_effect=OSError()):
            with self.assertRaisesRegex(OSError, "установите Arimo"):
                render_month_png("ДЕКАБРЬ", [("КНИГИ", 1)], [])

    def test_multi_day_column_uses_separate_row_styles(self):
        from datetime import date
        from bot.schedule_style import CellStyle, ColumnStyle
        from bot.schedule_png import _style_rows
        wed, sun = date(2026, 11, 4), date(2026, 11, 8)
        colors = [CellStyle(color=color) for color in ("#ff0000", "#880000", "#0000ff")]
        col = ColumnStyle(CellStyle(), {wed: CellStyle(), sun: CellStyle()},
                          {wed: [(colors[0],), (colors[1],)], sun: [(colors[2],)]})
        rows = list(_style_rows([col], [[sun]], [1], [(["Даты"], [["А"], ["Б"], ["В"]])],
                                [[[wed, wed, sun]]]))
        self.assertEqual([row[0] for row in rows[2:]], colors)

    def test_caption_does_not_consume_first_name_style(self):
        from datetime import date
        from bot.schedule_style import CellStyle, ColumnStyle
        from bot.schedule_png import _style_rows
        day = date(2026, 11, 1)
        label, first, second = [CellStyle(color=c) for c in ("#00FF00", "#FF0000", "#0000FF")]
        col = ColumnStyle(CellStyle(), {day: CellStyle()}, {day: [(label, first), (label, second)]})
        rows = list(_style_rows([col], [[day]], [1], [(["Дата"], [["Звук"], ["А"], ["Б"]])],
                                [[[None, day, day]]]))
        self.assertEqual([row[0] for row in rows[2:]], [label, first, second])

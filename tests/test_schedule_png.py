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

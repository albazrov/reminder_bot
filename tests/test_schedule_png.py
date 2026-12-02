import unittest
from io import BytesIO

from PIL import Image

from bot.schedule_png import render_month_png


class SchedulePngTest(unittest.TestCase):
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
        full_width, full_height = image_size("Александра Сергеевна")
        long_width, long_height = image_size("Александра " * 12)
        self.assertLess(short_width, full_width)
        self.assertEqual(short_height, full_height)
        self.assertLess(full_width, long_width)
        self.assertGreater(long_height, full_height)

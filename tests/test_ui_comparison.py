import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from scripts.ui import report


class Comparison(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        widths = patch.object(report, "WIDTHS", (320,))
        widths.start()
        self.addCleanup(widths.stop)
        screens = patch.object(report, "SCREENS", {"task": "Задача", "team": "Команда"})
        screens.start()
        self.addCleanup(screens.stop)
        for side in ("base", "head"):
            (self.root / side).mkdir()
            for screen in report.SCREENS:
                image = Image.new("RGB", (320, 800))
                if side == "head":
                    image.putpixel((1, 1), (0, 1, 0))
                    if screen == "task":
                        image.putpixel((10, 10), (0, 100, 0))
                        image.putpixel((11, 10), (0, 0, 255))
                image.save(self.root / side / f"320-{screen}.png")

    def test_outside_same_screen_and_missing_requirement(self):
        result = report.compare(self.root, "UI: task@320 10,10,1,1 | Имя\nUI: team | Подпись")
        task, team = result["rows"]
        self.assertEqual((task["status"], task["pixels"], task["outside"]), ("unexpected", 2, 1))
        self.assertEqual(team["status"], "same")
        self.assertEqual(result["unseen"], ["team | Подпись"])
        self.assertTrue((self.root / "diff/320-task.png").is_file())

    def test_isolated_pixel_noise_only(self):
        before = Image.new("RGB", (10, 10))
        after = before.copy()
        for delta, count in [(7, 0), (8, 0), (9, 1), (255, 1)]:
            after.putpixel((1, 1), (0, 0, delta))
            self.assertEqual(report.measure(before, after, [])[1], count)
        after.putpixel((1, 1), (0, 0, 7))
        after.putpixel((1, 2), (0, 0, 7))
        self.assertEqual(report.measure(before, after, [])[1], 2)

    def test_multiple_areas_and_scope(self):
        body = "UI: task@320 10,10,1,1 | Имя\nUI: task@320 11,10,1,1 | Дата"
        self.assertEqual(report.compare(self.root, body)["rows"][0]["hits"], [0, 1])
        for scope, status in [("UI: none", "unexpected"), ("", "unknown"), ("UI: task | Имя", "expected"),
                              ("UI: none\nUI: task | Имя", "unknown"), ("UI: xx | Имя", "unknown"),
                              ("UI: task@320 0,0,321,1 | Дата", "unknown")]:
            with self.subTest(scope=scope):
                self.assertEqual(report.compare(self.root, scope)["rows"][0]["status"], status)

    def test_incomplete_capture_and_escaped_pr(self):
        (self.root / "head/320-task.png").unlink()
        result = report.compare(self.root, "UI: task | <script>bad()</script>")
        self.assertEqual(result["rows"][0]["status"], "missing")
        self.assertFalse(result["unseen"])
        with patch.dict(os.environ, GITHUB_STEP_SUMMARY=""):
            page = report.render(dict(result, base="a", head="b", pr=1))
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;", page)

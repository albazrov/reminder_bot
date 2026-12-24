import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from bot import config


class SchedulePngFontTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(config, "PROJECT_DIR", self.root))
        stack.enter_context(patch.dict(os.environ, {}, clear=True))

    def test_only_known_families_are_accepted(self):
        self.assertEqual(config.schedule_png_font(), "Arimo")
        for value, expected in (
            ("Arimo", "Arimo"), ("  dejavu   SANS ", "DejaVu Sans"),
            ("arial", "Arial"), ("Liberation Sans", "Liberation Sans"),
            ("", "Arimo"), ("../Arial.ttf", "Arimo"), ("/tmp/font.ttf", "Arimo"),
            ("unknown", "Arimo"),
        ):
            with self.subTest(value=value):
                os.environ["SCHEDULE_PNG_FONT"] = value
                self.assertEqual(config.schedule_png_font(), expected)

    def test_file_priority_and_quoted_family_name(self):
        os.environ["SCHEDULE_PNG_FONT"] = "Arial"
        (self.root / "credentials.env").write_text(
            'SCHEDULE_PNG_FONT="Liberation Sans"\n', encoding="utf-8",
        )
        self.assertEqual(config.schedule_png_font(), "Liberation Sans")
        primary = self.root / "reminder_bot_credentials.env"
        primary.write_text("SCHEDULE_PNG_FONT=DejaVu Sans\n", encoding="utf-8")
        self.assertEqual(config.schedule_png_font(), "DejaVu Sans")
        primary.write_text("SCHEDULE_PNG_FONT=\n", encoding="utf-8")
        self.assertEqual(config.schedule_png_font(), "Arial")

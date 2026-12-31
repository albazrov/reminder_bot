import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from bot.posters.runtime import DEFAULT, MOSCOW, _render_pair, build


class PosterCacheTest(unittest.TestCase):
    def test_artwork_is_reused_but_schedule_and_approval_stay_fresh(self):
        self.addCleanup(_render_pair.cache_clear)
        now = datetime(2027, 1, 1, 18, tzinfo=MOSCOW)
        with tempfile.TemporaryDirectory() as tmp, patch("bot.posters.runtime.schedule") as schedule, \
                patch("bot.posters.runtime.load_templates") as load, \
                patch("bot.posters.runtime.render_png", side_effect=lambda *args: args[-1].encode()) as render:
            root = Path(tmp)
            assets = ["templates/nbc-layers.json", "fonts/Kraskario.ttf", "fonts/Kraskario_italic.ttf"]
            for name in assets:
                (root / name).parent.mkdir(exist_ok=True)
                (root / name).touch()
            schedule.return_value = {now.date(): "причастие"}
            first = build(root, None, DEFAULT, now, now)
            first[2].clear()
            again = build(root, None, dict(DEFAULT, folder="Другой зал"), now, now)
            self.assertEqual(again[2], {"tg": b"tg", "slide": b"slide"})
            self.assertNotEqual(first[3], again[3])
            self.assertEqual(render.call_count, 2)
            self.assertEqual(schedule.call_count, 2)
            schedule.return_value[now.date()] = "молитвенное"
            build(root, None, DEFAULT, now, now)
            self.assertEqual(render.call_count, 4)
            for name in assets:
                (root / name).write_bytes(b"new")
                build(root, None, DEFAULT, now, now)
            self.assertEqual(load.call_count, 5)
            self.assertEqual(render.call_count, 10)
            self.assertEqual(_render_pair.cache_info().currsize, 2)
            (root / assets[0]).unlink()
            with self.assertRaises(FileNotFoundError):
                build(root, None, DEFAULT, now, now)

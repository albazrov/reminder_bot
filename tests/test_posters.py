import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

from bot.posters import Release, prepare, schedule, sundays
from bot.posters.render import render
from bot.service_registry import ServiceRegistry


class PosterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.registry = ServiceRegistry(self.root / "sample.sqlite3")
        self.registry.initialize(1001, -10001)
        self.registry.schedule_source_key = "current"
        self.release = Release(datetime(2027, 1, 8, 18, tzinfo=timezone.utc))
        self.days = sundays(date(2027, 1, 10), 5)

    def test_calendar(self):
        self.assertEqual(self.release.start, self.days[0])
        self.assertEqual(self.release.prepare_at.day, 7)
        self.assertEqual(self.days[-1], date(2027, 2, 7))
        self.assertEqual(Release(datetime(2027, 1, 10, tzinfo=timezone.utc)).start, self.days[0])
        for count in (0, 6):
            with self.assertRaises(ValueError):
                sundays(self.days[0], count)

    async def test_real_registry_and_renderer_boundary(self):
        rows = [["assembly", str(day), "* 2-я часть", "нет"] for day in self.days]
        rows[1][3] = "Членское"
        rows += [["assembly", str(self.days[0]), "Причастие", "ответственный"],
                 ["sound", str(self.days[2]), "2я часть", "лишнее"]]
        self.registry.save_schedule_notes("other", "1", [["assembly", str(self.days[0]), "2я часть", "лишнее"]])
        self.registry.save_schedule_notes("current", "2", rows)
        with patch("bot.posters.render.render", return_value={"tg": b"a", "slide": b"b"}) as build:
            result = await prepare(self.registry, self.release, self.root)
            self.assertEqual(set(result), {"tg", "slide"})
            self.assertEqual(list(build.call_args.args[0].values()), ["причастие", "членское", "", "", ""])

    def test_communion_without_an_assignee_refreshes_the_last_sunday(self):
        from bot.posters.weekly import read_rows

        rows = [["assembly", str(day), "2я часть", "нет"] for day in self.days]
        self.registry.save_schedule_notes("current", "before", rows)
        self.assertEqual(schedule(self.registry, self.days[0])[self.days[-1]], "")
        for i, (value, expected) in enumerate([
            ("", "причастие"), (None, "причастие"), ("  ", "причастие"),
            ("Нет", ""), ("-", ""), ("—", ""), ("ответственный", "причастие"),
        ]):
            with self.subTest(value=value):
                changed = rows + [["assembly", "2027-02-07", "* Причастие", value]]
                self.registry.save_schedule_notes("current", f"after{i}", changed)
                current = schedule(self.registry, self.days[0])
                self.assertEqual(current[self.days[-1]], expected)
                self.assertEqual(read_rows(self.root / "sample.sqlite3", self.release), current)

    def test_missing_is_not_empty(self):
        self.registry.save_schedule_notes("current", "1", [["assembly", str(self.days[0]), "2я часть", "нет"]])
        self.assertEqual(schedule(self.registry, self.days[0], 1), {self.days[0]: ""})
        with self.assertRaisesRegex(ValueError, "2027-01-17"):
            schedule(self.registry, self.days[0], 2)

    def test_paths(self):
        self.assertEqual(self.release.disk_paths(), {"16x9": "/01_СЛАЙДЫ (nbc.church)/Готовые презентации для проектора и трансляции/01 ЯНВАРЬ 2027/10.01.2027/Служение/Собрание_2027-01-10_16x9.png"})
        paths = self.release.disk_paths("/НБЦ/{год}/{месяц}", "{начало}_{конец}_{формат}.png", ("1x1", "16x9"))
        self.assertEqual(paths["1x1"], "/01_СЛАЙДЫ (nbc.church)/Готовые презентации для проектора и трансляции/01 ЯНВАРЬ 2027/10.01.2027/НБЦ/2027/01/2027-01-10_2027-02-07_1x1.png")
        for folder in ("/НБЦ", "/../", "/{ошибка}"):
            with self.assertRaises(ValueError):
                self.release.disk_paths(folder, "файл.png", ("1x1", "16x9"))

    def test_disk_year_rollover(self):
        release = Release(datetime(2026, 12, 31, 18, tzinfo=timezone.utc))
        self.assertEqual(release.disk_paths("Трансляция", base_path="/НБЦ")["16x9"],
                         "/НБЦ/01 ЯНВАРЬ 2027/03.01.2027/Трансляция/Собрание_2027-01-03_16x9.png")

    def test_missing_sunday(self):
        with self.assertRaises(ValueError):
            render({self.days[0]: "", self.days[2]: ""}, self.root)

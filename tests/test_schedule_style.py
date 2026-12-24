"""Оформление из локального Excel. Все данные книг синтетические."""
import os
import tempfile
import unittest
from datetime import date
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Color, Font, PatternFill, Side

from bot.schedule_style import editor_accents, load_schedule_style
from bot.services import ScheduleColumn


_MONTH = date(2026, 12, 1)
_PAIRS = ScheduleColumn(("основная", "дежурные"), "pairs")
_SINGLE = ScheduleColumn(("дополнение",), "single")


class ScheduleStyleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.path = base / "test" / "latest-schedule.xlsx"
        self.path.parent.mkdir(mode=0o700)
        directory = patch("bot.schedule_style.backup_directory", return_value=base)
        directory.start()
        self.addCleanup(directory.stop)
        environment = patch.dict(os.environ, REMINDER_BOT_ENV="test")
        environment.start()
        self.addCleanup(environment.stop)

    def save(self):
        book = Workbook()
        book._fonts[0].name = "Arimo"
        sheet = book.active
        sheet.title = " Декабрь26 "
        sheet.merge_cells("A1:B1")
        sheet["A1"] = " ДЕЖУРНЫЕ "
        sheet["C1"] = "Дополнение"
        sheet["A1"].fill = PatternFill("solid", fgColor="F0C0D0")
        sheet["A1"].font = Font(bold=True, color="FF123456", size=16)
        sheet["A1"].alignment = Alignment(horizontal="center", vertical="center")
        sheet["A1"].border = Border(left=Side(style="thin"))
        sheet.column_dimensions["A"].width = 28
        sheet.column_dimensions["B"].width = 35
        sheet.row_dimensions[1].height = 30
        sheet["A2"] = date(2026, 12, 6)
        sheet["A2"].fill = PatternFill("solid", fgColor=Color(indexed=2))
        sheet["A3"] = "Задача"
        sheet["A3"].fill = PatternFill("solid", fgColor="ABCDEF")
        sheet["B3"] = "Пример"
        sheet["B3"].alignment = Alignment(horizontal="right", vertical="top")
        sheet["B3"].font = Font(italic=True, color=Color(theme=1, tint=0.5))
        sheet["B4"] = "Пример 2"
        sheet["C3"] = "09.12"
        sheet["C4"] = "Пример 3"
        sheet["A5"] = "13 декабря"
        sheet["A5"].fill = PatternFill("solid", fgColor="FFF0AA")
        sheet["A6"] = "Задача 2"
        sheet["B6"] = "Пример 4"
        sheet["C6"] = "19.12 – 21.12"
        sheet["C7"] = "Пример 5"
        sheet["D8"] = "КОММЕНТАРИИ к графику"
        sheet["A9"] = "27.12"
        book.save(self.path)
        book.close()
        self.path.chmod(0o600)

    def test_extra_person_repeats_task_style_without_moving_next_task(self):
        from bot.schedule_png import _style_rows

        book = Workbook()
        sheet = book.active
        sheet.title = "Декабрь26"
        day = date(2026, 12, 6)
        sheet.append(["Дежурные", None])
        sheet.append([day, None])
        sheet.append(["Звук", "А"])
        sheet.append(["Сборка", "Б"])
        sheet.append([None, "В"])
        for row, color in enumerate(("FF0000", "0000FF", "00FFFF"), 3):
            sheet.cell(row, 2).fill = PatternFill("solid", fgColor=color)
        book.save(self.path)
        book.close()
        self.path.chmod(0o600)
        styles = load_schedule_style(_MONTH, [_PAIRS], task_names={"звук", "сборка"})
        blocks = [(["06.12"], [["", name] for name in "АБВГ"])]
        missing = list(_style_rows(styles, [[day]], [2], blocks,
                                   row_tasks=[[["звук", "новая", "сборка", "сборка"]]]))
        self.assertEqual(missing[3], [None, None])
        rows = list(_style_rows(styles, [[day]], [2], blocks,
                                row_tasks=[[["звук", "звук", "сборка", "сборка"]]]))
        self.assertEqual([row[1].fill for row in rows[2:]],
                         ["#FF0000", "#FF0000", "#0000FF", "#00FFFF"])

    def test_editor_uses_only_known_task_colours(self):
        self.save()
        roles = [{"name": "задача"}, {"name": "Пример"}]
        with patch("bot.schedule_plan._columns", return_value=[_PAIRS]):
            editor_accents(None, "sound", "2026-12", roles)
        self.assertEqual(roles, [{"name": "задача", "color": "#ABCDEF"}, {"name": "Пример", "color": "#F0C0D0"}])
        self.assertNotIn("задача", repr(load_schedule_style(_MONTH, [_PAIRS])))

    def test_editor_uses_single_column_header_as_fallback(self):
        self.save()
        roles = [{"name": "Книги"}]
        with patch("bot.schedule_plan._columns", return_value=[ScheduleColumn(("дежурные",), "single")]):
            editor_accents(None, "books", "2026-12", roles)
        self.assertEqual(roles[0]["color"], "#F0C0D0")

    def test_reads_only_styles_for_each_group_and_date(self):
        self.save()
        extra, main = load_schedule_style(_MONTH, [_SINGLE, _PAIRS])
        self.assertEqual(main.header.fill, "#F0C0D0")
        self.assertEqual(main.header.color, "#123456")
        self.assertEqual(main.header.size, 16)
        self.assertTrue(main.header.bold)
        self.assertEqual((main.header.align, main.header.vertical), ("center", "center"))
        self.assertEqual((main.header.width, main.header.height), (28, 30))
        first = date(2026, 12, 6)
        second = date(2026, 12, 13)
        self.assertEqual(list(main.dates), [first, second])
        self.assertEqual(main.dates[first].fill, "#FF0000")
        self.assertEqual(main.dates[second].fill, "#FFF0AA")
        self.assertEqual(len(main.rows[first]), 2)
        self.assertEqual(len(main.rows[second]), 1)
        task, name = main.rows[first][0]
        self.assertEqual(task.width, 28)
        self.assertEqual(name.width, 35)
        self.assertIsNone(name.height)
        self.assertEqual((name.align, name.vertical), ("right", "top"))
        self.assertTrue(name.italic)
        self.assertEqual(name.color, "#808080")
        self.assertNotIn("Пример", repr(main))
        self.assertEqual(len(extra.rows[date(2026, 12, 9)][0]), 1)
        self.assertIsNone(extra.matching_date(first))
        self.assertEqual(extra.matching_date(date(2026, 12, 20)), date(2026, 12, 19))
        self.assertEqual(extra.matching_date(date(2026, 12, 16)), date(2026, 12, 19))
        self.assertIsNone(extra.matching_date(date(2027, 12, 19)))
        self.assertEqual(main.matching_date(second), second)

    def test_does_not_change_invalid_solid_border_on_disk(self):
        self.save()
        with ZipFile(BytesIO(self.path.read_bytes())) as source, ZipFile(self.path, "w") as out:
            for name in source.namelist():
                data = source.read(name)
                if name == "xl/styles.xml":
                    data = data.replace(b'style="thin"', b'style="solid"')
                if name == "xl/worksheets/sheet1.xml":
                    data = data.replace(b'ref="A1:D9"', b'ref="A1"')
                out.writestr(name, data)
        original = self.path.read_bytes()
        with self.assertLogs("bot.schedule_style", level="WARNING"):
            main, = load_schedule_style(_MONTH, [_PAIRS])
        self.assertIn(date(2026, 12, 6), main.dates)
        self.assertEqual(self.path.read_bytes(), original)

    def test_missing_month_header_or_copy(self):
        self.assertIsNone(load_schedule_style(_MONTH, [_PAIRS]))
        self.save()
        self.assertIsNone(load_schedule_style(date(2026, 11, 1), [_PAIRS]))
        unknown = ScheduleColumn(("неизвестно",), "single")
        self.assertIsNone(load_schedule_style(_MONTH, [unknown]))
        main, missing = load_schedule_style(_MONTH, [_PAIRS, unknown])
        self.assertIsNotNone(main)
        self.assertIsNone(missing)
        with patch.dict(os.environ, REMINDER_BOT_ENV="prod"):
            self.assertIsNone(load_schedule_style(_MONTH, [_PAIRS]))
        with patch.dict(os.environ, REMINDER_BOT_ENV="../test"):
            self.assertIsNone(load_schedule_style(_MONTH, [_PAIRS]))

    def test_refuses_unsafe_or_oversize_copy_before_parsing(self):
        self.save()
        with patch("bot.schedule_style._load_workbook") as read:
            for limit in ("_MAX_FILE_BYTES", "_MAX_UNPACKED_BYTES"):
                with self.subTest(limit=limit), patch("bot.schedule_style." + limit, 10):
                    self.assertIsNone(load_schedule_style(_MONTH, [_PAIRS]))
            self.path.chmod(0o644)
            self.assertIsNone(load_schedule_style(_MONTH, [_PAIRS]))
            self.path.chmod(0o600)
            target = self.path.rename(self.path.with_name("source.xlsx"))
            self.path.symlink_to(target)
            with self.assertLogs("bot.schedule_style", level="WARNING"):
                self.assertIsNone(load_schedule_style(_MONTH, [_PAIRS]))
            read.assert_not_called()

    def test_bad_zip_does_not_break_rendering_or_log_contents(self):
        self.path.write_bytes(b"private-schedule-data")
        self.path.chmod(0o600)
        with self.assertLogs("bot.schedule_style", level="WARNING") as logs:
            self.assertIsNone(load_schedule_style(_MONTH, [_PAIRS]))
        self.assertNotIn("private-schedule-data", str(logs.output))

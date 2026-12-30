import unittest

from bot.reminder_links import compile_links
from bot.max_api import reminder_message_parts
from bot.ui import _encode_marker_value as encode, escape_rich_text, plain_text


def link(url, label="Программа"):
    return f"[[nbc-link:{encode(url)}:{encode(label)}]]"


class ReminderLinks(unittest.TestCase):
    def test_interpolation_is_not_markup(self):
        raw = link("https://example.org") + "<a>"
        template = "🔔 {service_name}\n" + link("https://example.org/?a=1&b=2#p", "А & Б")
        rendered = compile_links(template).format(service_name=raw)
        self.assertEqual(plain_text(rendered), "🔔 " + raw + "\nА & Б")
        html = escape_rich_text(rendered)
        self.assertEqual(html.count("<a "), 1)
        self.assertIn('href="https://example.org/?a=1&amp;b=2#p">А &amp; Б</a>', html)

    def test_validation(self):
        for url in ("javascript:void(0)", "http://host", "https://a@b", "https://", "https://host/ a"):
            with self.assertRaises(ValueError):
                compile_links(link(url))
        with self.assertRaises(ValueError):
            compile_links(link("https://host", "{service_name}"))

    def test_max_chunks(self):
        text = "А"*3899 + compile_links(link("https://example.org"))
        parts = reminder_message_parts(text)
        self.assertEqual(len(parts), 2)
        self.assertIn(">Программа</a>", escape_rich_text(parts[-1]))

    def test_journal_preserves_labels_without_mentions(self):
        from bot.reminder_journal import visible_telegram_text
        from bot.reminder_links import message_fields
        from bot.ui import user_link
        text = user_link(1, "👤") + compile_links(link("https://example.org/?a&b", "А & Б"))
        fields = message_fields(visible_telegram_text(escape_rich_text(text)))
        self.assertEqual(fields, {"body":"👤А & Б", "links":[dict(start=2, end=7, url="https://example.org/?a&b")]})

    def test_two_links_and_legacy_templates(self):
        from bot.app import _render_group_reminder
        template = ("{sunday_date}\n{task_assignments}\n"
                    + link("https://telemost.yandex.ru/j/123", "онлайн-встреча") + " · "
                    + link("https://example.org/program?a=1&b=2#date") + "\n{event_notes}")
        text = _render_group_reminder(template, {}, {"name":"Собрание","id":"assembly"}, {}, {},
                                      "10.01.2027", task_assignments_text="Звук", event_notes="<дата>")
        self.assertEqual(plain_text(text), "10.01.2027\nЗвук\nонлайн-встреча · Программа\n<дата>")
        rendered = escape_rich_text(text)
        self.assertEqual(rendered.count("<a "), 2)
        self.assertIn("https://example.org/program?a=1&amp;b=2#date", rendered)
        self.assertIn("&lt;дата&gt;", rendered)
        original = "Программа https://example.org/?a=b&x=y"
        self.assertEqual(compile_links(original), original)

    def test_max_budget_counts_escaped_addresses(self):
        text = compile_links(("Текст & "+link("https://example.org/"+"x"*1500))*4)
        parts = reminder_message_parts(text)
        self.assertEqual("".join(parts),text)
        self.assertTrue(all(len(escape_rich_text(p)) <= 3900 for p in parts))
        with self.assertRaises(ValueError):
            compile_links(link("https://example.org/"+"&"*1500))

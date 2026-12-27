"""A reviewed Telegram change keeps answers visible without moving historical rows."""
import unittest
from unittest.mock import patch

from bot.admin_report import report_text
from bot.personal_delivery import delivery_accounts, delivery_chains
from bot.personal_reminders import personal_reminder_forecast
from tests import test_personal_delivery


class TeamConfirmationStatusTest(unittest.TestCase):
    def setUp(self):
        self.case = test_personal_delivery.PersonalDeliveryTest()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.approve()
        self.registry = self.case.registry
        self.event = self.case.day.isoformat()
        self.registry.set_confirmation("sound", self.event, "звук", 2001, "confirmed")

    def assert_status(self, report_label, rule_label):
        report = report_text(
            self.registry, self.registry.get_service("sound"), self.case.day,
            {"звук": ["Анна"]}, 1001, 4096,
        )
        self.assertIn(report_label, report)
        forecast = personal_reminder_forecast(
            self.registry, 1001, "sound", self.case.day, self.case.now,
        )
        self.assertIn(rule_label, "\n".join(forecast))

    def test_report_and_forecast_follow_latest_answer_across_account_changes(self):
        self.case.switch()
        self.assert_status("✅ подтвердил(а)", "— принял.")
        self.assertIsNone(self.registry.get_confirmation("sound", self.event, "звук", 2002))
        self.registry.set_confirmation("sound", self.event, "звук", 2002, "declined")
        self.case.switch(2003)
        self.assert_status("🚫 не сможет", "— отказался.")
        self.case.switch(2001)
        self.assert_status("🚫 не сможет", "— отказался.")
        self.assertEqual(self.registry.get_confirmation("sound", self.event, "звук", 2001), "confirmed")
        with self.registry._connection() as db:
            chain = delivery_chains(db)[2001]
            self.assertEqual(chain, (2001, 2003, 2002, 2001))
            for account in set(chain):
                self.assertEqual(delivery_accounts(db, account), chain)

        for changed in (True, False):
            _, actual = self.registry.set_confirmation("sound", self.event, "звук", 2001, "confirmed")
            self.assertEqual(actual, changed)
            self.assert_status("✅ подтвердил(а)", "— принял.")

    def test_clock_rollback_keeps_click_order_on_return_and_change(self):
        with patch("bot.service_registry._utc_now", return_value="2020-01-01T10:00:00+00:00"):
            self.case.switch()
            self.registry.set_confirmation("sound", self.event, "звук", 2002, "declined")
            self.assert_status("🚫 не сможет", "— отказался.")
            self.case.switch(2001)
            self.registry.set_confirmation("sound", self.event, "звук", 2001, "confirmed")
            self.assert_status("✅ подтвердил(а)", "— принял.")
            self.registry.set_confirmation("sound", self.event, "звук", 2001, "declined")
            self.assert_status("🚫 не сможет", "— отказался.")

    def test_missing_audit_does_not_transfer_an_answer_by_name_or_timestamp(self):
        self.case.switch()
        with self.registry._connection() as db:
            db.execute("DELETE FROM configuration_audit WHERE action='team_telegram_bound'")
            self.assertEqual(delivery_chains(db), {})
        self.assert_status("⏳ нет ответа", "— время прошло, отправка не зафиксирована.")

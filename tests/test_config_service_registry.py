import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bot import config


class TelegramProxyConfigTest(unittest.TestCase):
    def test_load_credentials_selects_mode_without_exposing_proxy_password(self):
        required = {
            "BOT_TOKEN": "token", "ADMIN_TG_ID": "1", "GROUP_CHAT_ID": "2",
            "YANDEX_PUBLIC_URL": "https://example.com",
        }
        url = "http://user:secret@127.0.0.1:7897"
        with tempfile.TemporaryDirectory() as tmp_dir, patch.object(
            config, "PROJECT_DIR", Path(tmp_dir)
        ), patch.dict(os.environ, {**required, "TELEGRAM_PROXY_URL": url}, clear=True):
            self.assertIsNone(config.load_credentials().telegram_proxy_url)
            os.environ["TELEGRAM_PROXY_MODE"] = "proxy"
            self.assertEqual(config.load_credentials().telegram_proxy_url, url)
            self.assertNotIn("secret", repr(config.load_credentials()))
            (Path(tmp_dir) / "reminder_bot_credentials.env").write_text(
                "TELEGRAM_PROXY_MODE=direct\n", encoding="utf-8"
            )
            self.assertIsNone(config.load_credentials().telegram_proxy_url)

    def test_invalid_proxy_settings_fail_without_disclosing_url(self):
        for mode, url, error_key in (
            ("other", None, "TELEGRAM_PROXY_MODE"),
            ("proxy", None, "TELEGRAM_PROXY_URL"),
            ("proxy", "http://user:secret@host:70000", "TELEGRAM_PROXY_URL"),
            ("proxy", "https://user:secret@host:7897", "TELEGRAM_PROXY_URL"),
            ("proxy", "socks4://secret@host:1080", "TELEGRAM_PROXY_URL"),
        ):
            with self.subTest(mode=mode, error_key=error_key):
                with self.assertRaisesRegex(RuntimeError, error_key) as exc:
                    config._telegram_proxy_url(mode, url)
                self.assertNotIn("secret", str(exc.exception))

    def test_socks4_user_id_accepts_an_explicit_empty_password(self):
        url = "socks4://user:@host:1080"
        self.assertEqual(config._telegram_proxy_url("proxy", url), url)


class ServiceRegistryPathTest(unittest.TestCase):
    def test_default_registry_path_is_in_private_runtime_directory(self):
        with tempfile.TemporaryDirectory() as tmp_dir, patch.object(
            config, "PROJECT_DIR", Path(tmp_dir)
        ), patch.dict(os.environ, {}, clear=True):
            path = config.service_registry_path()

        self.assertEqual(path, Path(tmp_dir) / ".runtime" / "reminder_bot.sqlite3")

    def test_registry_path_can_be_configured_in_environment(self):
        with patch.dict(
            os.environ, {"REMINDER_BOT_DB_PATH": "/srv/reminder/data.sqlite3"}
        ):
            self.assertEqual(
                config.service_registry_path(),
                Path("/srv/reminder/data.sqlite3"),
            )

    def test_credentials_file_registry_path_takes_environment_fallback(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            project_dir = Path(tmp_dir)
            (project_dir / "credentials.env").write_text(
                "REMINDER_BOT_DB_PATH=./persistent/service.sqlite3\n",
                encoding="utf-8",
            )
            with patch.object(config, "PROJECT_DIR", project_dir), patch.dict(
                os.environ, {}, clear=True
            ):
                self.assertEqual(
                    config.service_registry_path(),
                    project_dir / "persistent" / "service.sqlite3",
                )

    def test_relative_registry_path_from_environment_is_project_relative(self):
        with tempfile.TemporaryDirectory() as tmp_dir, patch.object(
            config, "PROJECT_DIR", Path(tmp_dir)
        ), patch.dict(
            os.environ, {"REMINDER_BOT_DB_PATH": "./persistent/service.sqlite3"}
        ):
            self.assertEqual(
                config.service_registry_path(),
                Path(tmp_dir) / "persistent" / "service.sqlite3",
            )


if __name__ == "__main__":
    unittest.main()

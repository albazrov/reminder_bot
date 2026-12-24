"""Загрузка креденшелов, шаблонов и расписания.

Приоритет:
1) файлы с префиксом reminder_bot_* в корне проекта;
2) короткие имена (credentials.env, templates.json, schedule_config.json,
   webapp_config.json);
3) переменные окружения процесса.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

PROJECT_DIR = Path(__file__).resolve().parent.parent
ENV_NAME = PROJECT_DIR.name  # 'test' или 'prod'


# ----------------------------
# .env-подобный парсер
# ----------------------------
def _parse_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        out[key.strip()] = val
    return out


def _first_existing(*paths: Path) -> Path | None:
    for p in paths:
        if p.exists():
            return p
    return None


# ----------------------------
# Credentials
# ----------------------------
@dataclass(frozen=True)
class Credentials:
    bot_token: str
    admin_tg_id: int
    group_chat_id: int
    timezone: str
    yandex_public_url: str
    telegram_proxy_url: str | None = field(default=None, repr=False)
    max_bot_token: str | None = field(default=None, repr=False)
    max_webhook_secret: str | None = field(default=None, repr=False)
    max_webhook_port: str = "8091"
    max_update_mode: str = "webhook"
    max_ca_file: str | None = None
    report_url: str | None = None
    report_port: str | None = None


def _report_url(value: str | None) -> str | None:
    """An invalid optional report URL must not break bot startup."""
    if not value or any(c.isspace() or ord(c) < 32 or c in "\\?#@" for c in value):
        return None
    try:
        url = urlsplit(value)
        if (url.scheme == "https" and url.hostname and url.path == "/reports/"
                and url.port != 0 and url.netloc.isascii() and "%" not in url.netloc):
            return value
    except ValueError:
        pass
    return None


def _telegram_proxy_url(mode: str, url: str | None) -> str | None:
    if mode == "direct":
        return None
    if mode != "proxy":
        raise RuntimeError("TELEGRAM_PROXY_MODE: укажите direct или proxy")
    if not url:
        raise RuntimeError("В режиме proxy задайте TELEGRAM_PROXY_URL")
    try:
        proxy = urlsplit(url)
        if (
            proxy.scheme in {"http", "socks4", "socks5"}
            and proxy.hostname
            and proxy.port is not None and proxy.port > 0
            and proxy.path in {"", "/"}
            and not proxy.query and not proxy.fragment
            and (proxy.username is None or proxy.password is not None)
            and not any(character.isspace() or ord(character) < 32 for character in url)
        ):
            return url
    except ValueError:
        pass
    raise RuntimeError(
        "TELEGRAM_PROXY_URL: укажите http://, socks4:// или socks5:// с хостом и портом. "
        "Для авторизации используйте формат логин:пароль@хост:порт"
    )


def load_credentials() -> Credentials:
    env_path = _first_existing(
        PROJECT_DIR / "reminder_bot_credentials.env",
        PROJECT_DIR / "credentials.env",
    )
    file_data = _parse_env_file(env_path) if env_path else {}

    def get(key: str, default: str | None = None) -> str | None:
        return file_data.get(key) or os.environ.get(key) or default

    token = get("BOT_TOKEN")
    admin = get("ADMIN_TG_ID")
    group = get("GROUP_CHAT_ID")
    yandex = get("YANDEX_PUBLIC_URL")

    missing = [k for k, v in {
        "BOT_TOKEN": token,
        "ADMIN_TG_ID": admin,
        "GROUP_CHAT_ID": group,
        "YANDEX_PUBLIC_URL": yandex,
    }.items() if not v]
    if missing:
        raise RuntimeError(f"Не заданы обязательные переменные: {', '.join(missing)}")

    return Credentials(
        bot_token=token,
        report_url=_report_url(get("REMINDER_REPORT_URL")),
        report_port=get("REMINDER_REPORT_PORT"),
        max_bot_token=get("MAX_BOT_TOKEN"),
        max_webhook_secret=get("MAX_WEBHOOK_SECRET"),
        max_ca_file=get("MAX_CA_FILE"),
        max_update_mode=get("MAX_UPDATE_MODE", "webhook").strip().lower(),
        max_webhook_port=get("MAX_WEBHOOK_PORT", "8091"),
        admin_tg_id=int(admin),
        group_chat_id=int(group),
        timezone=get("TIMEZONE", "Europe/Moscow"),
        yandex_public_url=yandex,
        telegram_proxy_url=_telegram_proxy_url(
            get("TELEGRAM_PROXY_MODE", "direct"), get("TELEGRAM_PROXY_URL")
        ),
    )


def load_timezone() -> ZoneInfo:
    env_path = _first_existing(
        PROJECT_DIR / "reminder_bot_credentials.env",
        PROJECT_DIR / "credentials.env",
    )
    file_data = _parse_env_file(env_path) if env_path else {}
    return get_tz(
        file_data.get("TIMEZONE")
        or os.environ.get("TIMEZONE")
        or "Europe/Moscow"
    )


def _credential_setting(name: str) -> str | None:
    env_path = _first_existing(
        PROJECT_DIR / "reminder_bot_credentials.env",
        PROJECT_DIR / "credentials.env",
    )
    file_data = _parse_env_file(env_path) if env_path else {}
    return file_data.get(name) or os.environ.get(name)


SCHEDULE_PNG_FONTS = ("Arimo", "DejaVu Sans", "Arial", "Liberation Sans")


def schedule_png_font() -> str:
    """Return a known family name, never a filename from the environment."""
    value = _credential_setting("SCHEDULE_PNG_FONT") or ""
    requested = " ".join(value.split()).casefold()
    return next(
        (name for name in SCHEDULE_PNG_FONTS if name.casefold() == requested),
        "Arimo",
    )


def prod_backup_keep() -> str | None:
    return _credential_setting("REMINDER_BOT_PROD_BACKUP_KEEP")


def backup_directory() -> Path | None:
    value = _credential_setting("REMINDER_BOT_BACKUP_DIR")
    if not value:
        return None
    directory = Path(value)
    if not directory.is_absolute() or ".." in directory.parts or directory == Path("/"):
        raise ValueError("REMINDER_BOT_BACKUP_DIR должен быть абсолютным путём к каталогу")
    return directory


def service_registry_path() -> Path:
    env_path = _first_existing(
        PROJECT_DIR / "reminder_bot_credentials.env",
        PROJECT_DIR / "credentials.env",
    )
    file_data = _parse_env_file(env_path) if env_path else {}
    configured_path = (
        file_data.get("REMINDER_BOT_DB_PATH")
        or os.environ.get("REMINDER_BOT_DB_PATH")
    )
    if configured_path:
        path = Path(configured_path).expanduser()
        return path if path.is_absolute() else PROJECT_DIR / path
    return PROJECT_DIR / ".runtime" / "reminder_bot.sqlite3"


@dataclass(frozen=True)
class WebAppConfig:
    host: str
    port: int
    public_url: str | None = None


def load_webapp_config(
    project_dir: Path = PROJECT_DIR,
    configured_path: Path | None = None,
) -> WebAppConfig:
    path = configured_path or _first_existing(
        project_dir / "reminder_bot_webapp_config.json",
        project_dir / "webapp_config.json",
    )
    if path is None or not path.is_file():
        raise RuntimeError("webapp_config.json не найден")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError("webapp_config.json должен содержать JSON-объект")
    host = data.get("host")
    port = data.get("port")
    if not isinstance(host, str) or not host.strip():
        raise RuntimeError("webapp_config.json: поле 'host' должно быть строкой")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise RuntimeError(
            "webapp_config.json: поле 'port' должно быть целым числом от 1 до 65535"
        )
    public_url = data.get("public_url")
    if public_url is not None:
        if not isinstance(public_url, str) or not public_url.strip():
            raise RuntimeError(
                "webapp_config.json: поле 'public_url' должно быть непустой HTTPS-ссылкой"
            )
        public_url = public_url.strip()
        parsed_url = urlsplit(public_url)
        try:
            parsed_url.port
        except ValueError:
            raise RuntimeError(
                "webapp_config.json: поле 'public_url' содержит некорректный порт"
            ) from None
        if (
            parsed_url.scheme != "https"
            or not parsed_url.hostname
            or any(character.isspace() for character in parsed_url.hostname)
            or parsed_url.username is not None
            or parsed_url.password is not None
            or parsed_url.fragment
        ):
            raise RuntimeError(
                "webapp_config.json: поле 'public_url' должно быть HTTPS-ссылкой "
                "без учётных данных и fragment"
            )
    return WebAppConfig(host=host.strip(), port=port, public_url=public_url)


# ----------------------------
# Templates
# ----------------------------
def load_templates() -> dict:
    path = _first_existing(
        PROJECT_DIR / "reminder_bot_templates.json",
        PROJECT_DIR / "templates.json",
    )
    if not path:
        raise RuntimeError("templates.json не найден")
    data = json.loads(path.read_text(encoding="utf-8"))
    if "general" not in data or "roles" not in data:
        raise RuntimeError("templates.json: ожидаются ключи 'general' и 'roles'")
    return data


# ----------------------------
# Schedule
# ----------------------------
def load_schedule() -> list[dict]:
    path = _first_existing(
        PROJECT_DIR / "reminder_bot_schedule_config.json",
        PROJECT_DIR / "schedule_config.json",
    )
    if not path:
        raise RuntimeError("schedule_config.json не найден")
    data = json.loads(path.read_text(encoding="utf-8"))
    jobs = data.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        raise RuntimeError("schedule_config.json: пустой список 'jobs'")
    return jobs


def get_tz(name: str) -> ZoneInfo:
    return ZoneInfo(name)

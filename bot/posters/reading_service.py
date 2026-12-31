"""Weekly reading plans. The schedule and delivery ledger belong to one bot."""
import asyncio
import base64
import json
import logging
import os
import re
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from PIL import Image

from ..max_api import AttachmentNotReady
from . import options, recipient
from .reading import FILES, reading_album
from .render import MONTHS
from .runtime import atomic
from .weekly import Disk, MOSCOW

LOG = logging.getLogger("reminder_bot.debug.reading")
ROOT = "/ПЛАН ЧТЕНИЯ/2027/png"
TITLE = "План чтения · {период}"


def week(day, root):
    """Match the archive's Jan 1 numbering, not ISO week numbers."""
    monday = day + timedelta(days=7 - day.weekday())
    year = monday.year
    match = re.search(r"/(\d{4})/png$", root)
    if match:
        year = int(match[1])
    first = date(year, 1, 1)
    last = date(year, 12, 31)
    start = first - timedelta(days=first.weekday())
    if not start <= monday <= last:
        raise ValueError("Для следующей недели выберите папку нужного года.")
    end = min(monday + timedelta(days=6), last)
    number = (monday - start).days // 7 + 1
    name = f"{number:02} нед {monday:%d.%m}-{end:%d.%m}"
    period = f"{monday.day} {MONTHS[monday.month-1]} — {end.day} {MONTHS[end.month-1]} {end.year}"
    return monday.isoformat(), root + "/" + name, period


def next_time(c, now):
    hour, minute = map(int, c["time"].split(":"))
    due = (now + timedelta(days=(c["day"]-now.weekday()) % 7)).replace(
        hour=hour, minute=minute, second=0, microsecond=0)
    return due if now < due + timedelta(minutes=1) else due + timedelta(days=7)


def thumbnails(files):
    result = []
    for name in FILES:
        with Image.open(BytesIO(files[name]), formats=["PNG"]) as image:
            image.thumbnail((360, 640))
            buf = BytesIO()
            image.convert("RGB").save(buf, "JPEG", quality=86)
            result.append(base64.b64encode(buf.getvalue()).decode())
    return result


async def download(folder):
    token = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "yandex").read_text().strip()
    files = {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45)) as session:
        disk = Disk(session, token)
        for name in FILES:
            result = await disk.api(folder + "/" + name, endpoint="/download")
            url = result["href"]
            target = urlsplit(url)
            if target.scheme != "https" or not (target.hostname or "").endswith((".yandex.ru", ".yandex.net")):
                raise RuntimeError("Яндекс Диск")
            async with session.get(url, allow_redirects=False) as response:
                response.raise_for_status()
                data = bytearray()
                async for part in response.content.iter_chunked(65536):
                    data.extend(part)
                    if len(data) > 10 * 1024**2:
                        raise ValueError("Размер PNG превышает 10 МБ.")
                files[name] = bytes(data)
    await asyncio.to_thread(reading_album, 0, files, "")
    return files


class ReadingPlan:
    def __init__(self, root, registry, bot):
        self.bot = bot
        self.registry = registry
        self.live = os.getenv("REMINDER_BOT_ENV") == "prod"
        self.prefix = "" if self.live else "/TEST"
        self.path = root / ("reading-prod.json" if self.live else "reading-test.json")
        self.lock = asyncio.Lock()
        self.preview_lock = asyncio.Lock()

    def read(self):
        if self.path.exists():
            return json.loads(self.path.read_text())
        config = dict(root=self.prefix + ROOT, tg="", max="", day=6, time="18:00",
                      photos=False, enabled=False, caption=TITLE, rich=[dict(text=TITLE, marks="", url="")])
        return dict(config=config, revision=0, sent={}, status="")

    def store(self, state):
        atomic(self.path, json.dumps(state, ensure_ascii=False).encode())

    def validate(self, c):
        if not isinstance(c, dict) or set(c) != {
                "root", "tg", "max", "day", "time", "photos", "enabled", "caption", "rich"}:
            raise ValueError("Проверьте настройки плана.")
        if (any(not isinstance(c[k], str) for k in ("caption", "root", "tg", "max", "time"))
                or type(c["day"]) is not int or c["day"] not in range(7)
                or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", c["time"])
                or any(type(c[k]) is not bool for k in ("enabled", "photos"))):
            raise ValueError("Проверьте расписание.")
        path = c["root"]
        if (not path.startswith(self.prefix + "/ПЛАН ЧТЕНИЯ/") or len(path) > 400
                or any(p in {"", ".", ".."} for p in path.split("/")[1:]) or re.search(r"[\\\x00-\x1f]", path)):
            raise ValueError("Путь должен начинаться с " + self.prefix + "/ПЛАН ЧТЕНИЯ/")
        if c["tg"] and not re.fullmatch(r"@[a-zA-Z0-9_]{5,32}", c["tg"]):
            recipient.chat_id(c["tg"])
        if c["max"] and not re.fullmatch(r"-[1-9]\d{0,18}", c["max"]):
            raise ValueError("Укажите отрицательный ID канала MAX.")
        if c["enabled"] and not (c["tg"] or c["max"]):
            raise ValueError("Укажите хотя бы один канал.")
        if c["caption"].count("{период}") > 1 or re.search("[{}]", c["caption"].replace("{период}", "")):
            raise ValueError("Проверьте подстановку периода.")
        options.caption(c, "20 сентября — 26 сентября 2027")

    def authorize(self, actor, c):
        self.registry.require_active_service_editor(actor, "assembly")
        if c["max"]:
            linked = (self.registry.get_service("assembly") or {}).get("max_chat_id")
            if int(c["max"]) != linked and not self.registry.is_super_admin(actor):
                raise PermissionError
            if not getattr(self.registry, "max_client", None):
                raise ValueError("MAX не подключён.")

    async def resolve(self, c, actor):
        self.authorize(actor, c)
        if c["tg"]:
            if c["tg"].startswith("@"):
                c["tg"] = str((await self.bot.get_chat(c["tg"])).id)
            await recipient.resolve(self.bot, c["tg"], actor, document=not c["photos"])
            if not self.live:
                chat = await self.bot.get_chat(int(c["tg"]))
                if chat.username or getattr(chat, "active_usernames", None):
                    raise ValueError("На TEST используйте закрытый тестовый чат.")
        if c["max"]:
            chat = await self.registry.max_client.request("GET", "/chats/" + c["max"])
            if chat.get("chat_id") != int(c["max"]) or (not self.live and chat.get("is_public") is not False):
                raise ValueError("Проверьте доступ к закрытому чату MAX.")
        self.authorize(actor, c)

    async def handle(self, action, actor, body, now):
        async with self.lock:
            self.registry.require_active_service_editor(actor, "assembly")
            state = self.read()
            c = state["config"]
            if action != "reading":
                if body.get("revision") != state["revision"]:
                    raise ValueError("Настройки изменились. Обновите страницу.")
                c = body["config"]
                self.validate(c)
                if action == "reading-save":
                    if c["enabled"]:
                        await self.resolve(c, actor)
                        due = next_time(c, now)
                        week(due.date(), c["root"])
                        state["first"] = due.isoformat()
                    state.update(config=c, actor=actor, revision=state["revision"]+1)
                    self.store(state)
            reply = dict(config=c, revision=state["revision"], status=state["status"])
        due = next_time(c, now)
        reply["due"] = due.strftime("%d.%m.%Y · %H:%M мск")
        try:
            _, folder, period = week(due.date(), c["root"])
            reply.update(folder=folder, period=period)
            if action == "reading-preview":
                async with self.preview_lock:
                    self.registry.require_active_service_editor(actor, "assembly")
                    files = await download(folder)
                    reply["images"] = await asyncio.to_thread(thumbnails, files)
        except Exception:
            reply["warning"] = "Не удалось получить три PNG. Проверьте год, папку и доступ к Диску."
        self.registry.require_active_service_editor(actor, "assembly")
        return reply

    async def tick(self, now):
        async with self.lock:
            state = self.read()
            c = state["config"]
            if not c["enabled"] or now.weekday() != c["day"] or now < datetime.fromisoformat(state["first"]):
                return
            due = next_time(c, now.replace(hour=0, minute=0, second=0))
            if not due <= now < due + timedelta(hours=1):
                return
            key = (now.date() + timedelta(days=7-now.weekday())).isoformat()
            ledger = state["sent"].setdefault(key, {})
            pending = [dest for dest in ("tg", "max") if c[dest] and dest not in ledger]
            if not pending or ledger.get("blocked"):
                return
            actor = state["actor"]
            try:
                self.validate(c)
                self.registry.require_active_service_editor(actor, "assembly")
                _, folder, period = week(now.date(), c["root"])
                files = await download(folder)
                text = options.caption(c, period)
            except Exception:
                ledger["blocked"] = True
                await self.warn(state, actor, key + " · Проверьте три PNG, настройки и права. Выпуск остановлен.")
                return
            for dest in pending:
                confirmed = 0
                label = key + (" · Telegram" if dest == "tg" else " · MAX")
                try:
                    route = dict(c, **{"max" if dest == "tg" else "tg": ""})
                    await self.resolve(route, actor)
                    if dest == "tg":
                        album = await asyncio.to_thread(reading_album, int(c["tg"]), files, period,
                                                        as_photos=c["photos"], html_caption=text)
                    else:
                        client = self.registry.max_client
                        attachments = [await client.reading_attachment(files[name], name, c["photos"])
                                       for name in FILES]
                    self.authorize(actor, route)
                    ledger[dest] = "pending"
                    state["status"] = label + " · результат неизвестен, проверьте канал."
                    self.store(state)
                    if dest == "tg":
                        messages = await self.bot(album)
                        if len(messages) != 3:
                            raise RuntimeError
                    else:
                        def still_authorized():
                            self.authorize(actor, route)
                            return True

                        # MAX allows multiple images, but only one document per message.
                        batches = [attachments] if c["photos"] else [[item] for item in attachments]
                        for index, batch in enumerate(batches):
                            for delay in (1, 2, 4, None):
                                try:
                                    await client.send_message(
                                        int(c["max"]), text if not index else "", is_current=still_authorized,
                                        html=True, attachments=batch,
                                    )
                                    break
                                except AttachmentNotReady:
                                    if delay is None:
                                        raise
                                    await asyncio.sleep(delay)
                            confirmed += len(batch)
                            if confirmed < len(FILES):
                                state["status"] = f"{label} · подтверждено {confirmed} из 3. Проверьте канал."
                                self.store(state)
                except Exception:
                    ledger[dest] = ledger.get(dest, "failed")
                    if confirmed:
                        label += f" · подтверждено {confirmed} из 3"
                    await self.warn(state, actor, label + " · отправка не подтверждена. Проверьте канал.")
                else:
                    ledger[dest] = "sent"
                    state["status"] = key + " · " + " · ".join(
                        ("Telegram" if channel == "tg" else "MAX") +
                        (" отправлено" if result == "sent" else " проверьте канал")
                        for channel, result in ledger.items())
                    self.store(state)

    async def warn(self, state, actor, message):
        state["status"] = message
        self.store(state)
        self.registry.require_active_service_editor(actor, "assembly")
        try:
            await self.bot.send_message(actor, "План чтения · " + message, parse_mode=None)
        except Exception as exc:
            LOG.error("План чтения · уведомление: %s", type(exc).__name__)

    async def run(self):
        while True:
            try:
                await self.tick(datetime.now(MOSCOW))
            except Exception as exc:
                LOG.error("План чтения: %s", type(exc).__name__)
            await asyncio.sleep(30)

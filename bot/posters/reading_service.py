"""Weekly reading plans. The schedule and delivery ledger belong to one bot."""
import asyncio
import base64
import json
import logging
import os
import re
import secrets
import unicodedata
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from yarl import URL

import aiohttp
from PIL import Image

from ..max_api import AttachmentNotReady
from . import options, recipient, reading_status as rs
from .reading import FILES, ReadingImageError, reading_album
from .render import MONTHS
from .runtime import atomic
from .weekly import Disk, DiskHTTPError, MOSCOW

LOG = logging.getLogger("reminder_bot.debug.reading")
ROOT = "/ПЛАН ЧТЕНИЯ/2027/png"
TITLE = "План чтения · {период}"


def album_caption(c, period):
    text = options.caption(c, period)
    if c["max"] and len(text) > 4000:
        raise ValueError("Сократите подпись и ссылки для MAX до 4000 символов с учётом разметки.")
    return text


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


class ReadingError(Exception):
    """Only locally constructed, safe messages may reach the UI."""

    def __init__(self, message, *, stage="Скачивание", temporary=False, code=None):
        super().__init__(message)
        self.stage, self.temporary, self.code = stage, temporary, code
        self.checked, self.invalid = [], []


def incident(stage, exc):
    code = secrets.token_hex(5)
    # Record only source locations. Exception messages may contain signed URLs.
    trace = exc.__traceback__
    locations = []
    while trace:
        locations.append(f"{Path(trace.tb_frame.f_code.co_filename).name}:{trace.tb_lineno}")
        trace = trace.tb_next
    LOG.error("План чтения · код %s · этап %s · %s · %s",
              code, stage, type(exc).__name__, " → ".join(locations[-4:]))
    return ReadingError(f"Не удалось проверить план. Повторите проверку или передайте администратору код {code}.")


async def download_url(disk, folder, name):
    # Ask for exact resources only. A 404 for /download alone is ambiguous.
    variants = dict.fromkeys((name, unicodedata.normalize("NFD", name)))
    for index, variant in enumerate(variants):
        path = folder + "/" + variant
        try:
            return (await disk.api(path, endpoint="/download"))["href"]
        except DiskHTTPError as exc:
            if exc.status != 404:
                raise
            if not index:
                parent = await disk.api(folder, fields="type")
                if parent is None:
                    raise ReadingError("Папка недели не найдена. Проверьте путь и разместите в ней три PNG.", stage="Поиск папки", temporary=True, code=404) from None
                if parent.get("type") != "dir":
                    raise ReadingError("Проверьте путь к папке недели на Диске.", stage="Поиск папки") from None
            if await disk.api(path, fields="type") is not None:
                raise ReadingError(f"Не удалось скачать «{name}». Проверьте файл и повторите проверку.") from None
    raise ReadingError(f"Нет файла «{name}». Добавьте его в папку недели.", stage="Наличие файла", temporary=True, code=404)


DOWNLOAD_HOSTS = {"downloader.disk.yandex.ru", "mds.storage.yandex.net"}


def checked_url(raw, base=None):
    try:
        if not isinstance(raw, str) or not raw or any(ord(ch) <= 32 or ch in "\\#" for ch in raw):
            raise ValueError
        url = URL(raw, encoded=True)
        if base:
            url = base.join(url)
        if (url.scheme == "https" and url.raw_host in DOWNLOAD_HOSTS and url.port == 443
                and "@" not in url.raw_authority and url.raw_user is None and url.raw_password is None and not url.fragment):
            return url
    except (ValueError, UnicodeError, TypeError):
        pass
    raise ReadingError("Недопустимый адрес скачивания. Проверьте подключение Диска.")


async def fetch_once(session, disk, folder, name):
    try:
        url = checked_url(await download_url(disk, folder, name))
    except (DiskHTTPError, aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
        exc.reading_stage = "Подключение к Диску"
        raise
    visited = set()
    for _ in range(4):
        if url in visited:
            raise ReadingError("Циклическое перенаправление Диска. Повторите проверку позже.")
        visited.add(url)
        async with session.get(url, allow_redirects=False) as response:
            if response.status in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                if not location:
                    raise DiskHTTPError(response.status)
                url = checked_url(location, url)
                continue
            if response.status != 200:
                raise DiskHTTPError(response.status)
            data = bytearray()
            async for part in response.content.iter_chunked(65536):
                if len(data) + len(part) > 10 * 1024**2:
                    raise ReadingError(f"«{name}» превышает 10 МБ. Уменьшите файл.")
                data.extend(part)
            return bytes(data)
    raise ReadingError("Слишком много перенаправлений Диска. Повторите проверку позже.")


async def fetch_png(session, disk, folder, name):
    for delay in (1, 2, None):
        try:
            return await fetch_once(session, disk, folder, name)
        except (DiskHTTPError, aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
            code = getattr(exc, "status", None)
            temporary = not code or code in (404, 408, 429) or 500 <= code < 600
            if delay and temporary:
                await asyncio.sleep(delay)
                continue
            if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
                reason = "Истекло время ожидания. Повторите проверку."
            elif code:
                reason = {
                    401: "Диск не подтвердил авторизацию (401). Проверьте подключение.",
                    403: "Доступ запрещён (403). Проверьте доступ к файлу.",
                    429: "Превышен лимит запросов (429). Повторите позже.",
                }.get(code, f"Ошибка скачивания (HTTP {code}). Повторите позже.")
            else:
                reason = "Проверьте соединение и повторите скачивание."
            raise ReadingError(f"«{name}». {reason}", stage=getattr(exc, "reading_stage", "Скачивание"),
                               temporary=temporary, code=code) from exc


def validate_png(data, name):
    try:
        if bytes.fromhex("0000000049454e44ae426082") not in data:
            raise ValueError
        with Image.open(BytesIO(data), formats=["PNG"]) as image:
            image.verify()
        with Image.open(BytesIO(data), formats=["PNG"]) as image:
            image.load()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ReadingError(f"«{name}». Замените повреждённый PNG.", stage="Проверка PNG") from exc


async def download(folder):
    try:
        token = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "yandex").read_text().strip()
        if not token:
            raise ValueError
    except (OSError, KeyError, ValueError):
        raise ReadingError("Нет подключения к Диску. Проверьте настройки сервера.", stage="Подключение к Диску") from None
    files = {}
    errors = {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45)) as session:
        disk = Disk(session, token)
        for name in FILES:
            try:
                data = await fetch_png(session, disk, folder, name)
                await asyncio.to_thread(validate_png, data, name)
            except ReadingError as exc:
                errors[name] = exc
                if exc.stage not in {"Наличие файла", "Проверка PNG"}:
                    break
            else:
                files[name] = data
    if errors:
        failure = next(iter(errors.values()))
        failure.checked = list(files)
        failure.invalid = list(errors)
        raise failure
    return files


def file_checks(exc):
    checks = dict.fromkeys(FILES, "Не проверен")
    for name in getattr(exc, "checked", ()):
        checks[name] = "✓"
    for name in FILES:
        if name in getattr(exc, "invalid", ()) or isinstance(exc, ReadingImageError) and name in str(exc):
            checks[name] = "Ошибка"
    return checks


class ReadingPlan:
    def __init__(self, root, registry, bot):
        self.bot = bot
        self.registry = registry
        self.live = os.getenv("REMINDER_BOT_ENV") == "prod"
        self.prefix = "" if self.live else "/TEST"
        self.path = root / ("reading-prod.json" if self.live else "reading-test.json")
        self.lock = asyncio.Lock()
        self.preview_lock = asyncio.Lock()
        self.running = False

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
        album_caption(c, "20 сентября — 26 сентября 2027")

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

    def view(self, state, c, now):
        result = rs.snapshot(state, now, self.running)
        due = next_time(c, now)
        if c == state["config"] and state.get("first"):
            due = max(due, datetime.fromisoformat(state["first"]))
        if result["rows"] and all(row["state"] == "sent" for row in result["rows"]) and rs.week_key(due) == result["week"]:
            due += timedelta(days=7)
        reply = dict(config=c, revision=state["revision"], status=state["status"],
                     due=rs.schedule_label(due), release=result)
        try:
            _, folder, period = week(now.date(), c["root"])
        except ValueError as exc:
            reply["warning"] = str(exc)
            result["action"] = None
        else:
            reply.update(folder=folder, period=period)
        return reply

    async def handle(self, action, actor, body, now):
        self.registry.require_active_service_editor(actor, "assembly")
        state = self.read()
        if action in ("reading", "reading-status"):
            return self.view(state, state["config"], now)
        if type(body.get("revision")) is not int or body["revision"] != state["revision"]:
            raise ValueError("Настройки изменились. Обновите страницу.")
        if action == "reading-preview":
            c = body["config"]
            self.validate(c)
            reply = self.view(state, c, now)
            if "folder" not in reply:
                return reply
            async with self.preview_lock:
                self.registry.require_active_service_editor(actor, "assembly")
                try:
                    files = await download(reply["folder"])
                    if c["tg"] and c["photos"]:
                        await asyncio.to_thread(reading_album, 0, files, reply["period"], as_photos=True)
                    reply["checks"] = dict.fromkeys(FILES, "✓")
                except (ReadingError, ReadingImageError) as exc:
                    reply["warning"] = str(exc)
                    reply["checks"] = file_checks(exc)
                    LOG.warning("План чтения · %s · %s · %s · %s · HTTP %s · %s",
                                rs.stamp(now), rs.week_key(now), getattr(exc, "stage", "Проверка PNG"),
                                type(exc.__cause__ or exc).__name__, getattr(exc, "code", None), str(exc))
                except Exception as exc:
                    reply["warning"] = str(incident("скачивание", exc))
                else:
                    try:
                        reply["images"] = await asyncio.to_thread(thumbnails, files)
                    except Exception as exc:
                        reply["warning"] = "Не удалось создать миниатюры. " + str(incident("миниатюры", exc))
            self.registry.require_active_service_editor(actor, "assembly")
            return reply
        if self.lock.locked():
            raise ValueError("Уже выполняется операция. Обновите статус.")
        async with self.lock:
            if action == "reading-save":
                c = dict(body["config"])
                self.validate(c)
                if c["enabled"]:
                    await self.resolve(c, actor)
                    due = next_time(c, now)
                    week(due.date(), c["root"])
                    if (not state["config"]["enabled"] or
                            (c["time"], c["day"]) != (state["config"]["time"], state["config"]["day"])):
                        state["first"] = due.isoformat()
                else:
                    if c["tg"].startswith("@"):
                        route = dict(c, max="")
                        await self.resolve(route, actor)
                        c["tg"] = route["tg"]
                    state.pop("first", None)
                key = rs.week_key(now)
                run = rs.run_for(state, key)
                for dest in rs.targets(state["config"]):
                    if state["sent"].get(key, {}).get(dest) in ("sent", "pending"):
                        detail = run.setdefault(dest, {})
                        detail.setdefault("recipient", state["config"][dest])
                        detail.setdefault("photos", state["config"]["photos"])
                if any(c[k] != state["config"][k] for k in ("enabled", "day", "time")):
                    for dest in rs.CHANNELS:
                        run.get(dest, {}).pop("retryAt", None)
                state.update(config=c, actor=actor, revision=state["revision"]+1)
                self.store(state)
            else:
                c = state["config"]
                self.validate(c)
                if c["tg"].startswith("@"):
                    raise ValueError("Для ручной отправки сохраните числовой ID канала Telegram.")
                live = rs.snapshot(state, now, False)
                key = live["week"]
                if (body.get("confirm") is not True or body.get("week") != key
                        or type(body.get("serial")) is not int or body["serial"] != live["serial"]):
                    raise ValueError("Выпуск изменился. Обновите статус и проверьте неделю.")
                if action == "reading-resolve":
                    await self.reconcile(state, live, body, actor, now)
                elif action == live["action"] and action in ("reading-send", "reading-retry"):
                    routes = [r["dest"] for r in live["rows"]
                              if r["state"] not in ("pending", "sent") and not r["locked"]]
                    if body.get("routes") != routes:
                        raise ValueError("Список получателей изменился. Проверьте отправку ещё раз.")
                    await self.execute(state, actor, now, routes)
                else:
                    raise ValueError("Нет доступных отправок. Обновите статус.")
        self.registry.require_active_service_editor(actor, "assembly")
        return self.view(state, c, now)

    async def reconcile(self, state, live, body, actor, now):
        dest, count = body.get("dest"), body.get("received")
        row = next((r for r in live["rows"] if r["dest"] == dest and r["state"] == "pending"), None)
        if not row or row["locked"] or type(count) is not int:
            raise ValueError("Проверьте получателя и число доставленных файлов.")
        key, c = live["week"], state["config"]
        await self.resolve(dict(c, **{"tg" if dest == "max" else "max": ""}), actor)
        run = rs.run_for(state, key)
        detail = run.setdefault(dest, {})
        low = detail.get("confirmed", 0)
        if count not in (range(low, 4) if dest == "max" and not c["photos"] else (0, 3)):
            raise ValueError("Нельзя снять подтверждение уже отправленного файла.")
        state["sent"][key][dest] = "sent" if count == 3 else "failed"
        detail.update(confirmed=count, recipient=c[dest], photos=c["photos"], time=rs.stamp(now),
                      reason="" if count == 3 else "Канал проверен. Подтвердите повтор вручную.", manualOnly=True)
        detail.pop("retryAt", None)
        run["serial"] = live["serial"] + 1
        rs.record(state, now, key, dest, f"Проверено вручную · {count} из 3")
        if count == 3:
            state["lastSuccess"] = state["status"] + " · " + rs.stamp(now)
        self.store(state)

    async def tick(self, now):
        if self.lock.locked():
            return
        async with self.lock:
            state = self.read()
            c = state["config"]
            if not c["enabled"] or now.weekday() != c["day"] or now < datetime.fromisoformat(state["first"]):
                return
            due = next_time(c, now.replace(hour=0, minute=0, second=0))
            deadline = min(due + timedelta(hours=1), due.replace(hour=0, minute=0) + timedelta(days=1))
            if not due <= now < deadline:
                return
            key = rs.week_key(now)
            run, slot = rs.run_for(state, key), state["sent"].get(key, {})
            pending = []
            for dest in rs.targets(c):
                detail = run.get(dest, {})
                if slot.get(dest) in ("sent", "pending") or detail.get("manualOnly"):
                    continue
                if detail.get("confirmed") and (detail.get("recipient") != c[dest]
                                                or detail.get("photos") != c["photos"]):
                    continue
                until = rs.cooldown(state, dest, detail)
                if until and now < until:
                    continue
                if detail.get("due") == due.isoformat():
                    if detail.get("preparing"):
                        if detail["attempt"] >= 3:
                            await self.interrupted(state, now, key, dest, detail)
                            continue
                    elif not detail.get("retryAt") or datetime.fromisoformat(detail["retryAt"]) > now:
                        continue
                elif not detail and slot.get("blocked"):
                    continue
                pending.append(dest)
            if pending:
                await self.execute(state, state["actor"], now, pending, due, deadline)

    async def interrupted(self, state, now, key, dest, detail):
        detail.pop("preparing")
        run = rs.run_for(state, key)
        run["serial"] += 1
        state["sent"][key][dest] = "failed"
        exc = ReadingError("Подготовка прервана. Повторите вручную.", stage="Подготовка файлов")
        rs.diagnose(state, now, key, dest, exc, exc.stage, False, detail, detail["attempt"],
                    reading_error=ReadingError)
        await self.warn(state, state["actor"], state["status"])

    async def execute(self, state, actor, now, routes, due=None, deadline=None):
        self.running = True
        try:
            await self.publish(state, actor, now, routes, due, deadline)
            run = rs.run_for(state, rs.week_key(now))
            run["serial"] += 1
            run.pop("phase", None)
            self.store(state)
        finally:
            self.running = False

    async def publish(self, state, actor, now, routes, due, deadline):
        key = rs.week_key(now)
        c = state["config"]
        run = rs.run_for(state, key)
        slot = state["sent"].setdefault(key, {})
        run.update(phase="preparing", attemptTime=rs.stamp(now), serial=run.get("serial", 0)+1, files={})
        run.pop("active", None)
        started = asyncio.get_running_loop().time()

        def clock():
            return now + timedelta(seconds=int(asyncio.get_running_loop().time() - started))

        def authorize(route):
            if rs.week_key(clock()) != key or deadline and clock() >= deadline:
                raise ReadingError("Срок прошёл. Проверьте неделю.", stage="Настройки и расписание")
            try:
                self.authorize(actor, route)
            except PermissionError as exc:
                raise ReadingError("Проверьте доступ к служению и каналу.", stage="Права администратора") from exc
            return True

        for dest in routes:
            detail = run.setdefault(dest, {})
            scheduled = due.isoformat() if due else None
            previous = detail.get("attempt", 0) if detail.get("due") == scheduled else 0
            if due:
                detail.update(due=scheduled, attempt=previous+1, preparing=True)
                detail.pop("retryAt", None)
            else:
                detail["manualAttempt"] = detail.get("manualAttempt", 0) + 1
            detail.update(recipient=c[dest], photos=c["photos"])
            for field in ("limited", "reason"):
                detail.pop(field, None)
        self.store(state)

        async def fail(dest, exc, stage, sending=False, blocked=False):
            detail = run[dest]
            if due:
                detail.pop("preparing", None)
            attempt = detail["attempt" if due else "manualAttempt"]
            value, temporary, delay = rs.diagnose(
                state, clock(), key, dest, exc, stage, sending, detail, attempt, reading_error=ReadingError)
            slot[dest] = "blocked" if blocked else value
            retry = clock() + timedelta(seconds=max(delay, 60 if attempt == 1 else 180))
            if temporary and deadline and attempt < 3 and retry < deadline and not detail.get("manualOnly"):
                detail["retryAt"] = retry.isoformat()
            self.store(state)
            # Notify once when intervention is needed, never on every scheduler tick.
            if due and "retryAt" not in detail and detail.get("notified") != detail["due"]:
                detail["notified"] = detail["due"]
                self.store(state)
                await self.warn(state, actor, state["status"])

        stage = "Настройки и расписание"
        try:
            self.validate(c)
            _, folder, period = week(now.date(), c["root"])
            text = album_caption(c, period)
            stage = "Права администратора"
            self.registry.require_active_service_editor(actor, "assembly")
            stage = "Подключение к Диску"
            files = await download(folder)
            run.update(files=dict.fromkeys(FILES, "✓"), phase="checked")
            slot.pop("blocked", None)
            self.store(state)
        except Exception as exc:
            run["files"] = file_checks(exc)
            for dest in routes:
                await fail(dest, exc, stage, blocked=True)
            return
        for dest in routes:
            detail = run[dest]
            route = dict(c, **{"max" if dest == "tg" else "tg": ""})
            run.update(phase="waiting", active=dest)
            self.store(state)
            stage, sending = "Проверка получателя", False
            try:
                await self.resolve(route, actor)
                stage = "Формирование альбома"
                count = detail.get("confirmed", 0)
                if dest == "tg":
                    album = await asyncio.to_thread(reading_album, int(route["tg"]), files, period,
                                                    as_photos=c["photos"], html_caption=text)
                else:
                    client = self.registry.max_client
                    attachments = [await client.reading_attachment(files[name], name, c["photos"])
                                   for name in FILES[count:]]
                stage = "Права администратора"
                authorize(route)
                run["phase"] = "sending"
                detail.pop("preparing", None)
                # A manual preflight must not consume a scheduled retry.
                detail.pop("retryAt", None)
                slot[dest] = "pending"
                state["status"] = f'{key} · {rs.CHANNELS[dest]} · результат неизвестен, проверьте канал.'
                self.store(state)
                stage, sending = "Отправка", True
                if dest == "tg":
                    messages = await self.bot(album)
                    if len(messages) != len(FILES):
                        raise RuntimeError
                else:
                    batches = [attachments] if c["photos"] else [[item] for item in attachments]
                    for batch in batches:
                        for delay in (1, 2, 4, None):
                            try:
                                result = await client.send_message(
                                    int(c["max"]), text if not count else "", is_current=lambda: authorize(route),
                                    html=True, attachments=batch)
                                if not result:
                                    raise ReadingError("Проверьте права на отправку.", stage="Права администратора")
                                break
                            except AttachmentNotReady:
                                if delay is None:
                                    raise
                                await asyncio.sleep(delay)
                        count += len(batch)
                        detail["confirmed"] = count
                        if count < len(FILES):
                            self.store(state)
            except Exception as exc:
                if isinstance(exc, ReadingImageError):
                    for name in FILES:
                        if name in str(exc):
                            run["files"][name] = "Ошибка"
                await fail(dest, exc, stage, sending)
            else:
                slot[dest] = "sent"
                detail.update(time=rs.stamp(clock()), confirmed=3)
                rs.record(state, clock(), key, dest, rs.LABELS["sent"])
                self.store(state)
            finally:
                run.pop("active", None)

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

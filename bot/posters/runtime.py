"""One publisher per bot instance. State and templates live outside the release."""
import asyncio
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile

import aiohttp
from aiogram.types import BufferedInputFile
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramAPIError, TelegramMigrateToChat

from . import Release, schedule
from . import recipient, options
from .render import MONTHS, load_templates
from .weekly import Disk, MOSCOW, render_png

DEFAULT = dict(freq=0, count=5, day=4, time="18:00", lead=24, owner=0, mode=0, paused=True,
               tg=False, cid="", sendAs=0, caption="Расписание собраний · {период}",
               disk=True, formats=0, folder="Служение", file="Собрание_{начало}_{формат}.png")
FORMATS = (("16x9",), ("16x9", "1x1"), ("1x1",))
LOG = logging.getLogger("reminder_bot.debug.posters")


def validate(c):
    if not isinstance(c, dict) or set(c) not in (set(DEFAULT), set(DEFAULT) | options.EXTRA) or any(
        type(c[k]) is not type(v) for k, v in DEFAULT.items()
    ):
        raise ValueError("Проверьте параметры выпуска")
    for key, limit in dict(freq=3, day=7, owner=2, mode=2, sendAs=2, formats=3).items():
        if not 0 <= c[key] < limit:
            raise ValueError("Проверьте параметры выпуска")
    if not 1 <= c["count"] <= 5 or c["lead"] not in (1, 6, 24, 48):
        raise ValueError("Проверьте количество воскресений и срок подготовки")
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", c["time"]):
        raise ValueError("Проверьте время публикации")
    if "weeks" in c:
        options.validate_extra(c)
    elif c["tg"]:
        recipient.chat_id(c["cid"])
    if not c["tg"] and not c["disk"]:
        raise ValueError("Выберите получателя")
    if not re.fullmatch(r"[^/\\{}\x00-\x1f]{1,120}", c["folder"]) or len(c["file"]) > 180:
        raise ValueError("Проверьте имя папки и файла")
    if "weeks" not in c and (len(c["caption"].encode("utf-16-le")) > 1800 or c["caption"].count("{период}") > 1):
        raise ValueError("Сократите подпись")


def delivery_end(pub):
    sunday = (pub + timedelta(days=6-pub.weekday())).replace(hour=12, minute=0)
    return max(pub + timedelta(hours=1), sunday)


def occurrence(c, now, anchor, *, delivery=False):
    validate(c)
    if c["freq"] == 2:
        pub = anchor
    else:
        hours, minutes = map(int, c["time"].split(":"))
        pub = anchor.replace(hour=hours, minute=minutes, second=0, microsecond=0)
        pub += timedelta(days=(c["day"] - anchor.weekday()) % 7)
        interval = timedelta(weeks=1+c["freq"])
        if pub < anchor:
            pub += interval
        if now >= pub:
            pub += ((now - pub) // interval) * interval
        cutoff = delivery_end(pub)
        if not delivery:
            cutoff = min(cutoff, pub + interval - timedelta(hours=c["lead"]))
        if now >= cutoff:
            pub += interval
    return Release(pub, c["count"], c["lead"], c.get("weeks", 0))


def atomic(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def asset_versions(root):
    assets = (root / "templates/nbc-layers.json", root / "fonts/Kraskario.ttf",
              root / "fonts/Kraskario_italic.ttf")
    versions = []
    for path in assets:
        info = path.stat()
        versions.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return tuple(versions)


def source_stamp(rows, versions):
    return hashlib.sha256(repr((sorted(rows.items()), versions)).encode()).hexdigest()


class Artwork(dict):
    stamp: str


def poster_images(root, rows):
    """Read schedule on every request but only render changed artwork."""
    versions = asset_versions(root)
    images = Artwork(_render_pair(root, tuple(sorted(rows.items())), versions))
    images.stamp = source_stamp(rows, versions)
    return images


@lru_cache(maxsize=2)
def _render_pair(root, entries, versions):
    # The current and next releases can overlap. Cache only immutable PNG bytes.
    templates = load_templates(root / "templates/nbc-layers.json")
    return tuple((kind, render_png(root, dict(entries), templates, kind)) for kind in ("slide", "tg"))


def build(root, registry, c, now, anchor, *, delivery=False):
    release = occurrence(c, now, anchor, delivery=delivery)
    paths = options.paths_for(release, c, FORMATS[c["formats"]])
    rows = schedule(registry, release.start, release.count)
    images = poster_images(root, rows)
    # A display-only rename must not turn a partial retry into a new send.
    delivery_config = options.delivery_config(c)
    digest = hashlib.sha256(json.dumps([delivery_config, release.publish_at.isoformat()], sort_keys=True).encode())
    for image in images.values():
        digest.update(hashlib.sha256(image).digest())
    dates = [f"{d.day} {MONTHS[d.month-1]}" for d in sorted(rows)]
    period = " — ".join([dates[0], dates[-1]]) if len(dates)>1 else dates[0]
    if "weeks" in c:
        options.caption(c, period)
    return release, paths, images, digest.hexdigest(), period


def approved_for(state, release):
    # Older local previews stored one fingerprint, itself bound to the publication date.
    return state.get("approvals", {}).get(release.start.isoformat(), state.get("approved"))


class Publisher:
    def __init__(self, root, registry, bot):
        self.root, self.registry, self.bot = root, registry, bot
        self.app_url = None
        self.path = root / "release.json"
        self.lock = asyncio.Lock()
        self.active_delivery = None

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else dict(config=DEFAULT, revision=0, log=[])

    def store(self, state, message, actor=None, *, settings=False, event=None, approval=None):
        author = "Бот reminder"
        if actor is not None:
            name = self.registry.service_admin_display_names("assembly").get(actor)
            author = name if isinstance(name, str) and name else f"Администратор {actor}"
        stamp = datetime.now(MOSCOW).strftime("%d.%m.%Y · %H:%M:%S мск")
        entry = dict(time=stamp, author=author, text=message)
        if approval:
            authors = state.setdefault("approval_authors", {})
            authors[approval] = author
            times = state.setdefault("approval_times", {})
            times[approval] = stamp
            if len(authors) > 24:
                oldest = next(iter(authors))
                del authors[oldest]
                times.pop(oldest, None)
            if state.get("preview_card", {}).get("version") == approval:
                state["preview_card"]["author"] = author
        if event:
            entry["event"] = event
        state["history"] = [entry,
                            *state.get("history", [dict(text=t) for t in state["log"]])][:30]
        # Delivery receipts advance the release, but do not invalidate a settings draft.
        state.setdefault("settings_revision", state["revision"])
        state["revision"] += 1
        if settings:
            state.update(settings_revision=state["revision"], settings_author=author, settings_time=stamp)
        state["log"] = [message, *state["log"]][:30]
        atomic(self.path, json.dumps(state, ensure_ascii=False).encode())

    async def channel(self, cid, actor, send_as):
        return await recipient.resolve(self.bot, cid, actor, document=bool(send_as))

    async def refresh_previous(self, state, now, current, actor):
        """With a lead of one or more weeks, earlier slides may still be in use."""
        from .delivery import deliver

        c = state["config"]
        for key, slot in list(state.get("deliveries", {}).items()):
            if (not slot.get("published") or key == current.start.isoformat()
                    or now >= datetime.fromisoformat(key).replace(hour=12, tzinfo=MOSCOW)):
                continue
            pub = datetime.fromisoformat(slot["publication"])
            if pub > now or occurrence(c, pub, pub).start.isoformat() != key:
                continue
            try:
                past = await asyncio.to_thread(build, self.root, self.registry, c, pub, pub, delivery=True)
                await deliver(self, state, past, actor, approved=False)
            except (ValueError, OSError):
                LOG.warning("Не удалось обновить афишу за %s", key)

    async def tick(self, now):
        async with self.lock:
            state = self.read()
            c = state["config"]
            if c["paused"] or ("weeks" in c and c["freq"] == 2):
                return
            actor = state["actor"]
            self.registry.require_active_service_editor(actor, "assembly")
            anchor = datetime.fromisoformat(state["anchor"])
            release = occurrence(c, now, anchor, delivery=True)
            upcoming = occurrence(c, now, anchor)
            if state.get("checked"):
                checked = datetime.fromisoformat(state["checked"])
                # Allow one final Telegram check even if the usual delay crosses the cutoff.
                end = delivery_end(release.publish_at) if c["freq"] != 2 else (
                    release.publish_at + timedelta(days=7-release.publish_at.weekday())
                ).replace(hour=0, minute=0, second=0, microsecond=0)
                error = state.get("tg_error")
                final_retry = (isinstance(error, dict) and error.get("release") == release.start.isoformat()
                               and checked < end - timedelta(minutes=2) <= now < end)
                slot = state.get("deliveries", {}).get(release.start.isoformat(), {})
                retry_due = any(checked.timestamp() < deadline <= now.timestamp()
                                for deadline in slot.get("retry_after", {}).values())
                if (not final_retry and not retry_due and now < checked + timedelta(minutes=15) and not checked < release.publish_at <= now
                        and not checked < upcoming.prepare_at <= now):
                    return
            if c.get("weeks") and c["disk"] and state.get("deliveries"):
                await self.refresh_previous(state, now, release, actor)
            if now < release.prepare_at or (c["freq"] == 2 and now.date() > release.start):
                if c.get("weeks") and state.get("deliveries"):
                    state["checked"] = now.isoformat()
                    atomic(self.path, json.dumps(state, ensure_ascii=False).encode())
                return
            try:
                prepared = await asyncio.to_thread(build, self.root, self.registry, c, now, anchor)
            except ValueError:
                if upcoming == release:
                    raise
                prepared = None
            if prepared:
                _, _, images, fingerprint, period = prepared
            choice = state.get("preview_choice", {})
            skipped = (choice.get("at") == upcoming.publish_at.isoformat() and not choice.get("send")
                       and (not prepared or choice.get("version", fingerprint) == fingerprint))
            if (prepared and not skipped and now < upcoming.publish_at
                    and state.get("preview") != fingerprint and state.get("published") != upcoming.start.isoformat()):
                from .preview import notify
                recipients = self.registry.list_service_admins("assembly") if c["owner"] else [actor]
                if "weeks" in c:
                    failed = await notify(self, state, prepared, recipients or [actor])
                else:
                    failed = False
                    for uid in recipients or [actor]:
                        try:
                            self.registry.require_active_service_editor(uid, "assembly")
                            for kind, png in images.items():
                                await self.bot.send_photo(uid, BufferedInputFile(png, filename=kind+".png"),
                                                          caption="Предпросмотр · "+period, parse_mode=None)
                        except (TelegramAPIError, PermissionError, TimeoutError, asyncio.TimeoutError):
                            failed = True
                state["preview"] = fingerprint
                self.store(state, ("Не всем доставлен предпросмотр · " if failed
                                   else "Предпросмотр отправлен · ") + period)
            if upcoming != release:
                prepared = await asyncio.to_thread(build, self.root, self.registry, c, now, anchor, delivery=True)
            release, paths, images, fingerprint, period = prepared
            key = release.start.isoformat()
            self.registry.require_active_service_editor(actor, "assembly")
            if now < release.publish_at:
                state["checked"] = now.isoformat()
                atomic(self.path, json.dumps(state, ensure_ascii=False).encode())
                return
            approved = c["mode"] or approved_for(state, release) == fingerprint
            if "weeks" in c:
                from .delivery import deliver, scheduled
                if not approved:
                    from .preview import missed
                    await missed(self, state, scheduled(state, release), actor, release)
                await deliver(self, state, prepared, actor, approved=approved)
                state["checked"] = now.isoformat()
                atomic(self.path, json.dumps(state, ensure_ascii=False).encode())
                return
            if c["disk"] and state.get("disk") != fingerprint and (approved or state.get("published") == key):
                try:
                    credential = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "yandex"
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=70)) as client:
                        disk = Disk(client, credential.read_text().strip())
                        base = await disk.destination(release, True, c["folder"])
                        uploaded = False
                        for fmt, path in paths.items():
                            png = images["slide" if fmt == "16x9" else "tg"]
                            result = await disk.publish(base.rsplit("/", 1)[0]+"/"+path.rsplit("/", 1)[1], png, True)
                            uploaded |= result == "uploaded and verified"
                except (OSError, aiohttp.ClientError, KeyError, RuntimeError, ValueError) as exc:
                    LOG.warning("Яндекс Диск: %s", type(exc).__name__)
                    if state.get("failed") != fingerprint:
                        state["failed"] = fingerprint
                        self.store(state, "Яндекс Диск · ошибка, повтор через 15 минут · "+period)
                else:
                    state.update(disk=fingerprint, published=key, failed=None)
                    self.store(state, "Яндекс Диск · проверено · "+period,
                               event="Загружено на Диск" if uploaded else "Проверено без повторной загрузки")
            if approved and c["tg"] and key not in state.get("sent", {}) and state.get("rejected") != fingerprint:
                try:
                    await self.channel(c["cid"], actor, c["sendAs"])
                except recipient.RecipientError as exc:
                    error = {"release": key, "message": str(exc)}
                    if state.get("tg_error") != error:
                        state["tg_error"] = error
                        self.store(state, "Telegram · "+str(exc))
                    state["checked"] = now.isoformat()
                    atomic(self.path, json.dumps(state, ensure_ascii=False).encode())
                    return
                state.pop("tg_error", None)
                state.setdefault("sent", {})[key] = "pending"
                self.store(state, "Telegram · отправка · "+period)
                args = dict(chat_id=int(c["cid"]), caption=c["caption"].replace("{период}", period),
                            parse_mode=None)
                file = BufferedInputFile(images["tg"], filename=f"Собрание_{key}_1x1.png")
                try:
                    if c["sendAs"]:
                        await self.bot.send_document(document=file, **args)
                    else:
                        await self.bot.send_photo(photo=file, **args)
                except TelegramMigrateToChat:
                    del state["sent"][key]
                    state["rejected"] = fingerprint
                    self.store(state, "Группа стала супергруппой. Введите новый ID и одобрите выпуск · "+period)
                except (TelegramBadRequest, TelegramForbiddenError):
                    del state["sent"][key]
                    state["rejected"] = fingerprint
                    self.store(state, "Telegram отклонил публикацию. Проверьте чат и одобрите повтор · "+period)
                except (TelegramAPIError, TimeoutError, asyncio.TimeoutError, OSError):
                    self.store(state, "Telegram · результат неизвестен. Проверьте чат · "+period)
                else:
                    state["sent"][key] = "sent"
                    self.store(state, "Telegram · отправлено · "+period, event="Отправлено в Telegram")

            state["checked"] = now.isoformat()
            atomic(self.path, json.dumps(state, ensure_ascii=False).encode())

    async def run(self):
        while True:
            try:
                await self.tick(datetime.now(MOSCOW))
            except Exception as exc:
                LOG.error("Афиша: %s", type(exc).__name__)
            await asyncio.sleep(60)

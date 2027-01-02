"""Friday slide delivery. Only the scheduled run may write to Disk."""
import argparse
import base64
import hashlib
import json
import os
import sqlite3
import asyncio
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import aiohttp
from PIL import Image, ImageDraw, ImageFont, ImageOps

from . import DISK_BASE, Release, rows_from_notes
from .render import MONTHS, load_templates

MOSCOW = ZoneInfo("Europe/Moscow")


def due(now):
    now = now.astimezone(MOSCOW)
    friday = now.replace(hour=18, minute=0, second=0, microsecond=0)
    friday -= timedelta(days=(now.weekday() - 4) % 7)
    if not timedelta() <= now - friday < timedelta(hours=42):
        return None
    return Release(friday)


def read_rows(db, release):
    with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as conn:
        sources = conn.execute("SELECT notes_json FROM schedule_notes").fetchall()
    if len(sources) != 1:
        raise ValueError("Нужен один однозначный источник графика")
    notes = {}
    for service, day, key, value in json.loads(sources[0][0]):
        if service == "assembly":
            notes.setdefault(day, []).append((key, value))
    return rows_from_notes(notes, release.start, release.count)


def slide_png(root, rows):
    if len(rows) != 5:
        raise ValueError("Для еженедельной афиши нужны 5 строк")
    return render_png(root, rows, load_templates(root / "templates/nbc-layers.json"), "slide")


def render_png(root, rows, templates, kind):
    t = templates[kind]
    square = kind == "tg"

    def layer(template, key):
        with Image.open(BytesIO(base64.b64decode(template["layers"][key])), formats=["PNG"]) as image:
            if image.size != (1920, template["height"]):
                raise ValueError("Неверные размеры слоя")
            return image.convert("RGBA")

    background = layer(templates["slide"], "background")
    if square:
        background = ImageOps.fit(background, (1920, 1920), Image.Resampling.LANCZOS, centering=(.9, .5))
    canvas = Image.alpha_composite(background, layer(t, "foreground")).convert("RGB")
    draw = ImageDraw.Draw(canvas)
    offset = (5 - len(rows)) * (t["dates"][-1]["y"] - t["dates"][0]["y"]) / 8
    for (day, label), d in zip(sorted(rows.items()), t["dates"]):
        for italic, text in [(False, f"{day.day:02} {MONTHS[day.month-1]}"), (True, label)]:
            if not text:
                continue
            style = t["event"] if italic else d
            file = "Kraskario_italic.ttf" if italic else "Kraskario.ttf"
            width = style["w"] if italic else 440
            size = round(style["size"])
            font = ImageFont.truetype(root / "fonts" / file, size)
            length = font.getlength(text)
            if length > width:
                size = int(size * width / length)
                if size < 68:
                    raise ValueError(f"Слишком длинная подпись за {day}")
                font = font.font_variant(size=size)
            up, down = font.getmetrics()
            baseline = int(offset + d["y"] + (d["h"] + up - down) / 2)
            x = style["x"] if italic or square else d["x"] + d["w"]
            draw.text((x, baseline), text, font=font, anchor="ls" if italic or square else "rs",
                      fill=tuple(style["rgb"]))
    buf = BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


def date_names(day):
    return {day.strftime(fmt) for fmt in ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d", "%d-%m-%Y",
                                          "%d-%m-%y", "%d_%m_%Y", "%d_%m_%y")} | {
        f"{day.day}.{day.month}.{day.year}"}


class DiskHTTPError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Яндекс Диск: HTTP {status}")


class Disk:
    def __init__(self, client, token):
        self.client = client
        self.token = token

    async def api(self, path, *, method="GET", endpoint="", **query):
        url = "https://cloud-api.yandex.net/v1/disk/resources" + endpoint
        url += "?" + urlencode(dict(path=path, **query))
        async with self.client.request(method, url, allow_redirects=False,
                                       headers={"Authorization": "OAuth " + self.token}) as resp:
            if resp.status == 404 and method == "GET" and not endpoint:
                return None
            if resp.status not in (200, 201, 202):
                raise DiskHTTPError(resp.status)
            return await resp.json(content_type=None)

    async def folder(self, parent, expected, match, write):
        hits = []
        offset = 0
        while True:
            result = await self.api(parent, limit=200, offset=offset)
            if result is None:
                raise RuntimeError("Родительская папка не найдена")
            page = result["_embedded"]
            hits.extend(i["name"] for i in page["items"] if i["type"] == "dir" and match(i["name"]))
            offset += len(page["items"])
            if offset >= page["total"]:
                break
            if not page["items"]:
                raise RuntimeError("Неполный список папок")
        if len(hits) > 1:
            raise RuntimeError("Неоднозначная папка назначения")
        if hits:
            return parent + "/" + hits[0]
        if not write:
            return None
        path = parent + "/" + expected
        await self.api(path, method="PUT")
        return path

    async def destination(self, release, write, folder):
        if not folder or "/" in folder or folder in (".", "..") or "{" in folder:
            raise ValueError("Укажите имя конечной папки")
        default = release.disk_paths(folder)["16x9"]
        month, day, leaf, filename = default[len(DISK_BASE)+1:].split("/")
        variants = date_names(release.start)
        parent = DISK_BASE
        for expected, match in [(month, lambda n: " ".join(n.upper().split()) == month),
                                (day, lambda n: n.strip() in variants),
                                (leaf, lambda n: n.strip().casefold() == leaf.casefold())]:
            parent = await self.folder(parent, expected, match, write)
            if parent is None:
                return None
        return parent + "/" + filename

    async def archive(self, target, original):
        digest = original.get("sha256", "")
        if (len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)
                or original.get("mime_type") != "image/png"):
            raise RuntimeError("Не удалось проверить исходную афишу")
        parent, name = target.rsplit("/", 1)
        directory = await self.folder(parent, "Архив", lambda n: n == "Архив", True)
        stamp = datetime.fromisoformat(original["modified"].replace("Z", "+00:00"))
        stamp = stamp.astimezone(MOSCOW).strftime("%Y%m%d-%H%M%S")
        dest = f"{directory}/{name[:-4]}_{stamp}_{digest[:16]}.png"
        backup = await self.api(dest)
        if backup is None:
            await self.api(dest, method="POST", endpoint="/copy", overwrite="false",
                           **{"from": target})
            for delay in (0, 1, 3, 6, 10):
                await asyncio.sleep(delay)
                backup = await self.api(dest)
                if backup and backup.get("sha256") == digest:
                    break
        if not backup or backup.get("sha256") != digest or backup.get("size") != original["size"]:
            raise RuntimeError("Не удалось подтвердить архивную копию")

    async def publish(self, target, png, write):
        digest = hashlib.sha256(png).hexdigest()
        existing = await self.api(target)
        if existing and existing.get("sha256") == digest:
            return "already verified"
        if not write:
            return "would archive and update" if existing else "ready"
        if existing is not None:
            await self.archive(target, existing)
        link = await self.api(target, endpoint="/upload",
                              overwrite="true" if existing is not None else "false")
        if existing is not None:
            current = await self.api(target)
            if not current or current.get("sha256") != existing["sha256"]:
                raise RuntimeError("Файл изменился после архивации")
        host = urlsplit(link["href"])
        if host.scheme != "https" or not (host.hostname or "").endswith((".yandex.net", ".yandex.ru", ".yandex.com")):
            raise RuntimeError("Неожиданный адрес загрузки")
        async with self.client.put(link["href"], data=png, allow_redirects=False,
                                   headers={"Content-Type": "image/png"}) as response:
            if response.status not in (200, 201, 202):
                raise RuntimeError(f"Загрузка: HTTP {response.status}")
        for delay in (0, 1, 3, 6):
            await asyncio.sleep(delay)
            meta = await self.api(target)
            if meta and meta.get("sha256") == digest and meta.get("size") == len(png):
                return "uploaded and verified"
        raise RuntimeError("Загруженный файл не подтверждён")


async def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--folder", default="Служение")
    parser.add_argument("--preview", type=Path)
    parser.add_argument("--scheduled", action="store_true")
    args = parser.parse_args()
    now = datetime.now(MOSCOW)
    release = due(now) if args.scheduled else Release(now)
    if not release:
        print("Outside delivery window")
        return
    rows = read_rows(args.db, release)
    png = slide_png(args.root, rows)
    if args.preview:
        args.preview.write_bytes(png)
    token = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "yandex").read_text().strip()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=70)) as client:
        disk = Disk(client, token)
        target = await disk.destination(release, args.scheduled, args.folder)
        if not target:
            print("Dry run: missing folder; will create on Friday")
            return
        if read_rows(args.db, release) != rows:
            raise RuntimeError("График изменился во время подготовки")
        status = await disk.publish(target, png, args.scheduled)
        print(release.start, status, target)


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError) as exc:
        raise SystemExit("Ошибка сети: " + type(exc).__name__) from None

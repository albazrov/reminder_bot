"""Poster delivery settings. Keep the original single-destination format readable."""
import html
import re
from datetime import timedelta

from ..reminder_links import valid_address
from . import DISK_BASE, MONTH_NAMES
from .recipient import chat_id

STANDARD = DISK_BASE + "/{папка месяца}/{дата}/Служение"
EXTRA = {"weeks", "routes", "folders", "rich"}


def route_mode(c, row):
    return row.get("sendAs", c["sendAs"])


def delivery_config(c):
    """Preserve old fingerprints for a uniform album. Names are display-only."""
    if "routes" not in c:
        return c
    routes = [dict(cid=r["cid"], topic=r["topic"]) for r in c["routes"]]
    modes = [route_mode(c, r) for r in c["routes"]]
    default = modes[0] if modes else c["sendAs"]
    for row, mode in zip(routes, modes):
        if mode != default:
            row["sendAs"] = mode
    return dict(c, routes=routes, sendAs=default)


def upgrade(c):
    if "weeks" in c:
        return c
    return dict(c, weeks=0, routes=[dict(cid=c["cid"], topic=0)] if c["cid"] else [],
                folders=[STANDARD.rsplit("/", 1)[0] + "/" + c["folder"].strip()],
                rich=[dict(text=c["caption"], marks="", url="")])


def caption(c, period):
    result = []
    plain = []
    if not isinstance(c["rich"], list) or len(c["rich"]) > 1024 or len(c["caption"]) > 1024:
        raise ValueError("Проверьте подпись")
    for run in c["rich"]:
        if (not isinstance(run, dict) or set(run) != {"text", "marks", "url"}
                or not all(isinstance(v, str) for v in run.values())
                or not re.fullmatch("b?i?u?s?", run["marks"])):
            raise ValueError("Проверьте форматирование подписи")
        plain.append(run["text"])
        text = html.escape(run["text"].replace("{период}", period))
        for tag in run["marks"]:
            text = f"<{tag}>{text}</{tag}>"
        if run["url"]:
            if not valid_address(run["url"]):
                raise ValueError("Укажите полный HTTPS-адрес ссылки")
            text = f'<a href="{html.escape(run["url"])}">{text}</a>'
        result.append(text)
    raw = "".join(plain)
    if raw != c["caption"] or sum(r["text"].count("{период}") for r in c["rich"]) != raw.count("{период}"):
        raise ValueError("Не разделяйте переменную {период} форматированием")
    if len(raw.replace("{период}", period).encode("utf-16-le")) > 2048:
        raise ValueError("Сократите подпись до 1024 символов")
    return "".join(result)


def validate_extra(c):
    if type(c["weeks"]) is not int or not 0 <= c["weeks"] <= 8:
        raise ValueError("Выберите первое воскресенье")
    routes, folders = c["routes"], c["folders"]
    if not isinstance(routes, list) or len(routes) > 20 or (c["tg"] and not routes):
        raise ValueError("Укажите от 1 до 20 получателей Telegram")
    seen = set()
    for row in routes:
        if (not isinstance(row, dict) or set(row) - {"sendAs"} not in ({"cid", "topic"}, {"cid", "topic", "name"})
                or type(route_mode(c, row)) is not int or route_mode(c, row) not in (0, 1)
                or ("name" in row and (not isinstance(row["name"], str) or not row.get("topic")
                                      or not row["name"].isprintable() or not 1 <= len(row["name"].strip()) <= 128))
                or not isinstance(row["cid"], str) or type(row["topic"]) is not int
                or not 0 <= row["topic"] < 2**31):
            raise ValueError("Проверьте чат и ID темы")
        pair = chat_id(row["cid"]), row["topic"]
        if pair in seen:
            raise ValueError("Чат с этой темой уже добавлен")
        seen.add(pair)
    if not isinstance(folders, list) or len(folders) > 20 or (c["disk"] and not folders):
        raise ValueError("Укажите от 1 до 20 папок на Диске")
    for number, folder in enumerate(folders, 1):
        prefix = f"Папка № {number}. "
        if not isinstance(folder, str) or not folder.startswith("/"):
            raise ValueError(prefix + "Начните путь с /, например /TEST/Афиша")
        if len(folder) > 900:
            raise ValueError(prefix + "Сократите путь до 900 символов")
        if "\n" in folder or "\r" in folder or " и добавить /" in folder:
            raise ValueError(prefix + "Введите один путь в строку. Для второго нажмите «＋ Добавить папку».")
        for part in folder.split("/")[1:]:
            if not part:
                raise ValueError(prefix + "Уберите повторный / или добавьте название папки")
            if part in (".", ".."):
                raise ValueError(prefix + "Замените . или .. названием папки")
            if part != part.strip():
                raise ValueError(prefix + "Уберите пробелы рядом с /")
    caption(c, "12 сентября — 19 сентября")


def paths_for(release, c, formats):
    if "weeks" not in c:
        return release.disk_paths(c["folder"], c["file"], formats)
    if not c["disk"]:
        return {}
    first = release.start
    tags = {"папка месяца": f"{first:%m} {MONTH_NAMES[first.month-1]} {first.year}",
            "дата": first.strftime("%d.%m.%Y"), "начало": first.isoformat(),
            "конец": (first + timedelta(weeks=release.count-1)).isoformat(),
            "год": first.strftime("%Y"), "месяц": first.strftime("%m")}
    paths = {}
    seen = set()
    if "/" in c["file"] or not c["file"].endswith(".png") or not c["file"][:-4].strip():
        raise ValueError("Укажите имя файла с расширением .png")
    for index, folder in enumerate(c["folders"]):
        for fmt in formats:
            path = folder + "/" + c["file"]
            for name, value in dict(tags, формат=fmt).items():
                path = path.replace("{" + name + "}", value)
            if (re.search(r'[{}\\\x00-\x1f]', path) or len(path) > 1024
                    or any(len(part) > 255 for part in path.split("/"))):
                raise ValueError("Проверьте длину пути и переменные в нём")
            if path.casefold() in seen:
                raise ValueError("Пути совпадают. Укажите разные папки и добавьте {формат} в имя файла")
            seen.add(path.casefold())
            paths[index, fmt] = path
    return paths

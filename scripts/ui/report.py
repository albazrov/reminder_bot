"""Compare two sets of offline Mini App screenshots against declared PR scope."""
import json
import os
import re
import sys
from collections import Counter
from html import escape
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw

SCREENS = json.loads(Path(__file__).with_name("screens.json").read_text())
WIDTHS = (320, 390, 1280)
HEIGHT = 800
LABELS = {
    "missing": "Нет пары снимков",
    "unexpected": "Вне задания",
    "unknown": "Требуется сверка с заданием",
    "expected": "В заявленной области",
    "same": "Без изменений",
}


def scope(body):
    rules, errors = [], []
    none = False
    for line in body.splitlines():
        if not line.strip().lower().startswith("ui:"):
            continue
        value = line.strip()[3:].strip()
        if value == "none":
            none = True
            continue
        target, _, reason = value.partition("|")
        match = re.fullmatch(r"([a-z]+)(?:@(320|390|1280)(?: (\d{1,4},\d{1,4},\d{1,4},\d{1,4}))?)?", target.strip())
        if not match or match[1] not in SCREENS or not reason.strip():
            errors.append(line)
            continue
        width = int(match[2]) if match[2] else None
        box = None
        if match[3]:
            x, y, w, h = map(int, match[3].split(","))
            if not w or not h or x + w > width or y + h > HEIGHT:
                errors.append(line)
                continue
            box = (x, y, x + w, y + h)
        rules.append(dict(screen=match[1], width=width, box=box, description=value))
    if none and rules:
        errors.append("UI: none несовместимо с перечнем изменений")
    return rules, none, errors


def measure(before, after, rules):
    channels = ImageChops.difference(before, after).split()
    delta = ImageChops.lighter(ImageChops.lighter(*channels[:2]), channels[2])
    mask = delta.point(lambda n: 255 if n > 1 else 0)
    # Chromium can jitter a single anti-aliased pixel even for identical assets.
    if mask.histogram()[255] == 1 and delta.getextrema()[1] <= 8:
        mask = Image.new("L", delta.size)
    outside = mask.copy()
    hits = []
    for index, rule in rules:
        box = rule["box"] or (0, 0, *mask.size)
        if mask.crop(box).getbbox():
            hits.append(index)
        outside.paste(0, box)
    overlay = after.convert("L").convert("RGB")
    overlay = Image.blend(overlay, Image.new("RGB", after.size, "white"), 0.6)
    for layer, color in [(mask, "#006cbb"), (outside, "#d21b32")]:
        overlay.paste(color, mask=layer)
        if box := layer.getbbox():
            x, y, right, bottom = box
            ImageDraw.Draw(overlay).rectangle((x, y, right - 1, bottom - 1), outline=color, width=2)
    return overlay, mask.histogram()[255], outside.histogram()[255], hits


def compare(folder, body):
    rules, none, errors = scope(body)
    declared = (none or rules) and not errors
    rows, seen, incomplete = [], set(), set()
    (folder / "diff").mkdir(exist_ok=True)
    for name in SCREENS:
        for width in WIDTHS:
            file = f"{width}-{name}.png"
            row = dict(screen=name, width=width, file=file, status="missing")
            rows.append(row)
            active = [(i, r) for i, r in enumerate(rules)
                      if r["screen"] == name and r["width"] in (None, width)]
            try:
                images = []
                for side in ("base", "head"):
                    with Image.open(folder / side / file) as png:
                        if png.size != (width, HEIGHT):
                            raise ValueError("Unexpected screenshot size")
                        images.append(png.convert("RGB"))
            except (OSError, ValueError):
                incomplete.update(i for i, _ in active)
                continue
            overlay, pixels, outside, hits = measure(*images, active if declared else [])
            seen.update(hits)
            state = "same"
            if pixels:
                overlay.save(folder / "diff" / file)
                state = ("unexpected" if outside else "expected") if declared else "unknown"
            row.update(status=state, pixels=pixels, outside=outside if declared else None, hits=hits)
    unseen = [r["description"] for i, r in enumerate(rules) if i not in seen | incomplete and declared]
    return dict(rows=rows, rules=rules, none=none, errors=errors, unseen=unseen)


def render(result):
    counts = Counter(row["status"] for row in result["rows"])
    title = f'PR #{result["pr"]} · Mini App'
    lines = [f'## {title}', f'Было `{result["base"]}` → стало `{result["head"]}`', ""]
    sections = []
    for status, label in LABELS.items():
        rows = [r for r in result["rows"] if r["status"] == status]
        keys = ", ".join(f'{r["screen"]}@{r["width"]}' for r in rows) if status != "same" else ""
        lines.append(f"- {label} · {counts[status]}  {keys}")
        if not rows:
            continue
        sections.append(f"<h2>{label} · {len(rows)}</h2>")
        for r in rows:
            name, width, file = r["screen"], r["width"], r["file"]
            detail = f"{SCREENS[name]} · {name}@{width}"
            if status == "missing":
                sections.append(f"<p>{detail} — проверьте журнал съёмки.</p>")
                continue
            detail += f' · {r["pixels"]} пикс.'
            if status == "unexpected":
                detail += f' · вне задания {r["outside"]}'
            opened = "" if status == "same" else " open"
            sections.append(f"<details{opened}><summary>{detail}</summary><article>")
            for side, caption in (("base", "Было"), ("head", "Стало"), ("diff", "Отличия")):
                if side == "diff" and status == "same":
                    continue
                link = f"{side}/{file}"
                sections.append(f'<figure>{caption}<a href="{link}"><img loading="lazy" src="{link}" alt="{caption}"></a></figure>')
            sections.append("</article></details>")
    lines += [f'- Заявлено без видимого результата · {len(result["unseen"])}',
              f'- Ошибки разметки UI · {len(result["errors"])}',
              "", "Скачайте артефакт ui-pr, распакуйте и откройте index.html."]
    if counts["unexpected"] or counts["unknown"] or result["unseen"] or result["errors"]:
        print("::warning::Сверьте изменения Mini App с заданием в отчёте ui-pr.")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            summary.write("\n".join(lines) + "\n")
    intro = [f'<h1>{title}</h1>', f'<p>Было <code>{result["base"]}</code><br>Стало <code>{result["head"]}</code></p>']
    declared = [r["description"] for r in result["rules"]]
    if result["none"]:
        declared.append("UI: none")
    for caption, values in [("Ошибки задания", result["errors"]), ("Заявлено без видимого результата", result["unseen"]),
                            ("Задание", declared or ["Область не указана. Сверьте все отличия."])]:
        if values:
            intro.append(f"<h2>{caption}</h2>" + "".join(f"<p>{escape(v)}</p>" for v in values))
    return """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Было и стало · Mini App</title>
<style>body{margin:auto;padding:20px;max-width:1450px;font:16px/1.5 system-ui;color:#153a38;background:#f2f6f7;overflow-wrap:anywhere}
details{background:white;border-radius:12px;padding:14px;margin:12px 0}summary{cursor:pointer;font-weight:600}
article{display:flex;gap:12px}figure{flex:1;margin:10px 0;text-align:center}img{display:block;max-width:100%;margin:auto}
@media(max-width:700px){article{display:block}}</style>""" + "".join(intro) + """
<p>Красный — вне заявленной области или без задания. Синий — внутри неё. Рамки отмечают границы различий.
Нажмите на снимок для увеличения. Совпадение области не подтверждает смысл правки.
Отсутствие отличий относится только к снятым состояниям и видимой части окна.</p>""" + "".join(sections) + "</html>"


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["pull_request"]
    result = compare(folder, event.get("body") or "")
    result.update(pr=int(event["number"]), base=event["base"]["sha"], head=event["head"]["sha"])
    (folder / "report.json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
    (folder / "index.html").write_text(render(result))
    if any(row["status"] == "missing" for row in result["rows"]):
        sys.exit("Не все пары снимков получены")

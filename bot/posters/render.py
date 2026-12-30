"""Локальная сборка PNG из доверенного шаблона и экранированных данных."""
import base64
import html
import json
import shutil
import subprocess
import tempfile
from io import BytesIO
from pathlib import Path

from PIL import Image

from . import sundays

MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
MAC_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def verify_png(raw, height):
    with Image.open(BytesIO(raw), formats=["PNG"]) as image:
        if image.size != (1920, height):
            raise ValueError("Неверные размеры слоя")
        image.verify()


def load_templates(path):
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("Размер пакета превышает 64 МБ")
    data = json.loads(path.read_text(encoding="utf-8"))
    templates = {t["name"]: t for t in data}
    if len(data) != 2 or set(templates) != {"tg", "slide"}:
        raise ValueError("Нужны оба шаблона")
    for name, t in templates.items():
        height = 1920 if name == "tg" else 1080
        if t["version"] != 2 or t["height"] != height or len(t["dates"]) != 5:
            raise ValueError("Нужен экспорт версии 2 с пятью строками")
        for role in ["photo", "gradients", "foreground"] + (["background"] if name == "slide" else []):
            verify_png(base64.b64decode(t["layers"][role], validate=True), height)
        for style in t["dates"] + [t["event"]]:
            for key in ("x", "y", "w", "h", "size"):
                v = style[key]
                if type(v) not in (int, float) or not 0 <= v <= 1920 or (key == "size" and v < 1):
                    raise ValueError("Неверная геометрия текста")
            if len(style["rgb"]) != 3 or not all(type(c) is int and 0 <= c <= 255 for c in style["rgb"]):
                raise ValueError("Неверный цвет")
    return templates


def page(t, rows, slide, fonts, separate=False):
    square = t['name']=='tg'

    def font(suffix):
        return base64.b64encode((fonts/('Kraskario'+suffix+'.ttf')).read_bytes()).decode()

    def layer(data, fit):
        return f'<img style="object-fit:{fit}" src="data:image/png;base64,{data}">'

    content = f"""<!doctype html><meta charset="utf-8"><style>
    @font-face{{font-family:K;src:url(data:font/ttf;base64,{font('')})}}
    @font-face{{font-family:K;font-style:italic;src:url(data:font/ttf;base64,{font('_italic')})}}
    img{{display:block}} body{{margin:0;overflow:hidden;font-family:K;white-space:nowrap}}
    img{{position:absolute;inset:0;width:1920px;height:{t['height']}px;object-position:90% center}}
    div{{position:absolute}}
    </style>"""
    for key in (('photo', 'gradients') if separate else ('background',)):
        content += layer(slide['layers'][key], 'cover')
    content += layer(t['layers']['foreground'], 'fill')
    offset = (5-len(rows))/2
    for i, (date, label) in enumerate(rows):
        d = dict(t['dates'][i])
        d['y'] += offset * (t['dates'][-1]['y']-t['dates'][0]['y'])/4
        for event, value in [(False,f'{date.day:02} {MONTHS[date.month-1]}'),(True,label)]:
            s = t['event'] if event else d
            x = s['x'] if square or event else d['x']+d['w']-440
            y = d['y']+(d['h']-s['h'])/2
            color = ','.join(map(str,map(int,s['rgb'])))
            align = 'left' if square or event else 'right'
            width = s['w'] if event else 440
            content += f"""<div style="left:{x:f}px;top:{y:f}px;width:{width:f}px;
            text-align:{align};font-size:{s['size']:f}px;line-height:{s['h']:f}px;
            font-style:{'italic' if event else 'normal'};color:rgb({color})">{html.escape(value)}</div>"""
    return content+"""<script>document.fonts.ready.then(()=>{
      for(const row of document.querySelectorAll('div')){
        if(row.scrollWidth>row.clientWidth) row.style.fontSize=
          parseFloat(getComputedStyle(row).fontSize)*row.clientWidth/row.scrollWidth+'px'
      }
    })</script>"""


def render(rows, root, *, separate=False):
    ordered = sorted(rows.items())
    if not ordered or sorted(rows) != sundays(ordered[0][0], len(rows)):
        raise ValueError("Воскресенья должны идти подряд")
    root = Path(root).resolve()
    templates = load_templates(root / "templates/nbc-layers.json")
    chrome = shutil.which("chromium") or shutil.which("google-chrome") or MAC_CHROME
    if not Path(chrome).is_file():
        raise RuntimeError("Установите Chromium для генерации афиш")
    images = {}
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        for name, template in templates.items():
            source = Path(tmp) / (name + ".html")
            target = source.with_suffix(".png")
            source.write_text(page(template, ordered, templates["slide"], root / "fonts", separate),
                              encoding="utf-8")
            subprocess.run([
                chrome, "--headless", "--disable-background-networking", "--disable-sync",
                "--no-first-run", "--user-data-dir=" + tmp + "/profile",
                "--force-device-scale-factor=1", "--window-size=1920," + str(template["height"]),
                "--virtual-time-budget=2000", "--screenshot=" + str(target), source.as_uri(),
            ], check=True, timeout=35, capture_output=True)
            images[name] = target.read_bytes()
            verify_png(images[name], template["height"])
    return images

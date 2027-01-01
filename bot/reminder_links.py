"""Compile editor links before substituting schedule data."""
import html
import re
from urllib.parse import urlsplit

from .ui import _decode_marker_value, _encode_marker_value

PREFIX = "[[nbc-link:"
LINK = re.compile(r"\[\[nbc-link:([\w-]+):([\w-]+)\]\]", re.ASCII)


def valid_address(url):
    try:
        parts = urlsplit(url)
        return bool(
            len(url) <= 2048 and url.lower().startswith("https://")
            and parts.hostname and parts.username is None and parts.port != 0
            and not re.search(r'[\s\x00-\x1f\x7f<>"\\{}]', url)
        )
    except ValueError:
        return False


def compile_links(template):
    if PREFIX not in template:
        return template
    error = "Проверьте выделенный текст и HTTPS-адрес ссылки."
    if template.count(PREFIX) != len(LINK.findall(template)):
        raise ValueError(error)

    def convert(match):
        try:
            address, label = map(_decode_marker_value, match.groups())
        except ValueError:
            raise ValueError(error) from None
        if (not valid_address(address) or not label.strip() or len(label) > 256
                or re.search(r'[{}\x00-\x1f\x7f]', label) or len(label.splitlines()) != 1):
            raise ValueError(error)
        if len((html.escape(address)+html.escape(label)).encode("utf-16-le")) // 2 + 15 > 3900:
            raise ValueError("Сократите адрес или подпись ссылки для MAX.")
        return f"\x00WEB:{_encode_marker_value(address)}:{_encode_marker_value(label)}\x00"

    return LINK.sub(convert, template)


def message_fields(text, key="body"):
    """Return UTF-16 offsets for the browser without exposing internal markup."""
    from .ui import _RICH_MARKER, plain_text
    if not text or "\x00WEB:" not in text:
        return {key: text}
    text = plain_text(text, keep_web=True)
    links = []
    pos = units = 0
    for match in _RICH_MARKER.finditer(text):
        units += len(text[pos:match.start()].encode("utf-16-le")) // 2
        end = units + len(plain_text(match.group()).encode("utf-16-le")) // 2
        try:
            url = _decode_marker_value(match["web_address"])
        except (ValueError, TypeError):
            url = ""
        if valid_address(url):
            links.append(dict(start=units, end=end, url=url))
        pos, units = match.end(), end
    return {key: plain_text(text), "links": links}

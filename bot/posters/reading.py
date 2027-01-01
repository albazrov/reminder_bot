"""Prepare a single Telegram album from an already selected week's files."""
from collections.abc import Mapping
from io import BytesIO

from aiogram.methods import SendMediaGroup
from aiogram.types import BufferedInputFile, InputMediaDocument, InputMediaPhoto
from PIL import Image

from ..schedule_png import fits_telegram_photo

FILES = ("Светлый.png", "Тёмный.png", "Облака.png")


class ReadingImageError(ValueError):
    """Validation message containing only a fixed local filename."""


def reading_album(
    chat_id: int | str, files: Mapping[str, bytes], period: str, *, as_photos: bool = False,
    html_caption: str | None = None,
) -> SendMediaGroup:
    """Validate the entire set before the caller can submit a media group."""
    media = InputMediaPhoto if as_photos else InputMediaDocument
    caption = f"План чтения · {period}" if html_caption is None else html_caption
    album = []
    for name in FILES:
        data = files.get(name)
        if data is None:
            raise ReadingImageError(f"Нет файла «{name}»")
        try:
            with Image.open(BytesIO(data), formats=["PNG"]) as image:
                image.load()
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
            raise ReadingImageError(f"Не удалось прочитать «{name}»") from exc
        if as_photos and not fits_telegram_photo(data):
            raise ReadingImageError(f"«{name}» не подходит для фото Telegram. Выберите «Файлы».")
        album.append(media(
            media=BufferedInputFile(data, filename=name),
            caption=None if album else caption or None,
            parse_mode="HTML" if html_caption is not None and not album else None,
        ))
    return SendMediaGroup(chat_id=chat_id, media=album)

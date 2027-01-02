"""Resolve a Telegram poster destination without posting a test message."""
import asyncio
import re

from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramForbiddenError,
    TelegramMigrateToChat, TelegramRetryAfter,
)


class RecipientError(ValueError):
    """A safe, user-facing message for the Telegram destination field."""


def chat_id(value):
    if not re.fullmatch(r"-[1-9][0-9]{0,15}", value) or abs(int(value)) >= 2**52:
        raise RecipientError("Введите числовой ID группы или канала со знаком минус.")
    return int(value)


def check_rights(chat, member, *, bot, document):
    status = member.status
    if status == "creator":
        return
    if status not in {"member", "administrator", "restricted"} or (
        status == "restricted" and not member.is_member
    ):
        raise RecipientError("Добавьте бота reminder в чат." if bot else "Вы не состоите в этом чате.")
    if chat.type == "channel":
        if status != "administrator" or not member.can_post_messages:
            raise RecipientError("Дайте боту reminder право публикации в канале." if bot else
                                 "У вас нет права публикации в этом канале.")
        return
    if status == "administrator":
        return
    permissions = chat.permissions
    if permissions is None:
        raise RecipientError("Telegram не вернул права группы. Проверьте настройки группы и повторите.")
    field = "can_send_documents" if document else "can_send_photos"
    if not getattr(permissions, field, False) or (status == "restricted" and not getattr(member, field, False)):
        media = "файлы" if document else "фото"
        who = "Бот reminder не может" if bot else "Вы не можете"
        raise RecipientError(f"{who} отправлять {media} в эту группу. Проверьте разрешения группы.")


async def resolve(bot, value, actor, *, document, topic=0):
    cid = chat_id(value)
    try:
        chat = await bot.get_chat(cid)
        kind = {"channel": "Канал", "group": "Группа", "supergroup": "Супергруппа"}.get(chat.type)
        if not kind or chat.id != cid:
            raise RecipientError("Укажите группу, супергруппу или канал Telegram.")
        if topic and not getattr(chat, "is_forum", False):
            raise RecipientError("В этой группе нет тем. Выберите общую тему.")
        for uid in (bot.id, actor):
            try:
                member = await bot.get_chat_member(cid, uid)
            except (TelegramBadRequest, TelegramForbiddenError) as exc:
                if uid != bot.id and chat.type != "channel":
                    raise RecipientError(
                        "Не удалось проверить ваше участие в группе. Проверьте, что вы в ней, "
                        "и назначьте бота reminder администратором для проверки участников."
                    ) from exc
                raise
            check_rights(chat, member, bot=uid == bot.id, document=document)
    except TelegramMigrateToChat as exc:
        raise RecipientError("Группа стала супергруппой. Введите её новый ID.") from exc
    except TelegramRetryAfter as exc:
        raise RecipientError(f"Telegram ограничил запросы. Повторите через {exc.retry_after} с.") from exc
    except TelegramForbiddenError as exc:
        raise RecipientError("У бота нет доступа к чату. Добавьте бота reminder и проверьте его права.") from exc
    except TelegramBadRequest as exc:
        if "chat not found" in exc.message.lower():
            raise RecipientError("Чат не найден. Проверьте ID и добавьте бота reminder в чат.") from exc
        raise RecipientError("Не удалось проверить участников. Проверьте ID и права бота на просмотр участников.") from exc
    except (TelegramAPIError, TimeoutError, asyncio.TimeoutError, OSError) as exc:
        raise RecipientError("Telegram не ответил. Повторите проверку позже.") from exc
    return f"{chat.title} · {kind}"

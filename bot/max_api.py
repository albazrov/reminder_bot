"""MAX group delivery and /here updates via webhook or test polling."""

import asyncio
import hashlib
import hmac
import json
import re
import sqlite3
import ssl
from urllib.parse import urlsplit
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone

from aiohttp import ClientError, ClientSession, ClientTimeout, FormData, TCPConnector, web

from .ui import escape_rich_text, has_italic, plain_text, screen_text_chunks, visible_units

API_URL = "https://platform-api2.max.ru"
WEBHOOK_PATH = "/max/webhook"
MAX_REMINDER_PART_UNITS = 3900
LINK_COMMAND = re.compile(r"/here\s+([A-Za-z0-9_-]{16})")


class MaxAPIError(RuntimeError):
    pass


class AttachmentNotReady(MaxAPIError):
    """The API explicitly rejected a message while processing uploads."""


class MaxHTTPError(MaxAPIError):
    def __init__(self, status: int):
        super().__init__(f"MAX HTTP {status}")
        self.status = status

    @property
    def permanent(self) -> bool:
        # Авторизация, доступ и ограничение частоты могут восстановиться.
        return 400 <= self.status < 500 and self.status not in {401, 403, 408, 425, 429}


def max_failure_reason(exc: Exception) -> str:
    if isinstance(exc, MaxHTTPError):
        return f"http_{exc.status}"
    return "max_api_error" if isinstance(exc, MaxAPIError) else "max_delivery_error"


def message_parts(text: str) -> list[str]:
    return screen_text_chunks(plain_text(text), limit=4000)


def schedule_message_parts(text: str) -> list[str]:
    """Keep note italics in the queue, stripping Telegram mentions before delivery."""
    if not has_italic(text):
        return message_parts(text)

    def split(value, limit):
        for part in screen_text_chunks(value, limit=limit):
            if has_italic(part) and visible_units(escape_rich_text(part)) > 4000:
                # Escaped workbook cells can exceed MAX's limit even if the visible text fits.
                yield from split(part, limit // 2)
            else:
                yield part

    return list(split(plain_text(text, keep_italic=True), 4000))


def reminder_message_parts(text: str) -> list[str]:
    # Use the same boundaries when rendering a correction and leave room for its heading.
    from .ui import _line_tokens

    result = []
    for part in screen_text_chunks(plain_text(text, keep_web=True), limit=MAX_REMINDER_PART_UNITS):
        if "\x00WEB:" not in part or visible_units(escape_rich_text(part)) <= MAX_REMINDER_PART_UNITS:
            result.append(part)
            continue
        chunk = []
        units = 0
        for token in _line_tokens(part):
            cost = visible_units(escape_rich_text(token))
            if cost > MAX_REMINDER_PART_UNITS:
                raise ValueError("Слишком длинная ссылка для MAX")
            if units + cost > MAX_REMINDER_PART_UNITS:
                result.append("".join(chunk))
                chunk = []
                units = 0
            chunk.append(token)
            units += cost
        if chunk:
            result.append("".join(chunk))
    return result


class MaxClient:
    def __init__(self, token: str, session: ClientSession):
        self._token = token
        self._session = session
        self._chat_locks: dict[int, asyncio.Lock] = {}
        self._background_chat_slots = asyncio.Semaphore(4)
        self._next_send: dict[int, float] = {}

    async def request(self, method, path, *, timeout_seconds=10, **kwargs):
        try:
            async with self._session.request(
                method, API_URL + path, headers={"Authorization": self._token},
                timeout=ClientTimeout(total=timeout_seconds), allow_redirects=False, **kwargs,
            ) as response:
                if not 200 <= response.status < 300:
                    if method == "DELETE" and path == "/messages" and response.status == 404:
                        error = await response.json(content_type=None)
                        if not isinstance(error, dict) or error.get("code") not in ("not.found", "message.not.found"):
                            raise MaxAPIError("MAX не подтвердил отсутствие сообщения")
                    if path == "/messages" and kwargs.get("json", {}).get("attachments"):
                        try:
                            error = await response.json(content_type=None)
                        except (ClientError, ValueError):
                            error = None
                        if isinstance(error, dict) and error.get("code") == "attachment.not.ready":
                            raise AttachmentNotReady("MAX обрабатывает вложение")
                    raise MaxHTTPError(response.status)
                result = await response.json()
                if not isinstance(result, dict):
                    raise MaxAPIError("Некорректный ответ MAX")
                return result
        except (ClientError, TimeoutError, asyncio.TimeoutError, ValueError):
            raise MaxAPIError("Ошибка запроса к MAX") from None

    async def upload_image(self, png: bytes) -> str:
        from .schedule_png import max_image_png

        png = await asyncio.to_thread(max_image_png, png)
        slot = await self.request("POST", "/uploads", params={"type": "image"})
        url = slot.get("url")
        if not isinstance(url, str):
            raise MaxAPIError("MAX не вернул адрес загрузки изображения")
        try:
            target = urlsplit(url)
            host = target.hostname or ""
            port = target.port
        except ValueError:
            raise MaxAPIError("Недопустимый адрес загрузки изображения MAX") from None
        if (target.scheme != "https" or target.username is not None or target.password is not None
                or port not in (443, None)
                or host != "iu.oneme.ru"):
            raise MaxAPIError("Недопустимый адрес загрузки изображения MAX")
        form = FormData()
        form.add_field("data", png, filename="schedule.png", content_type="image/png")
        try:
            async with self._session.post(
                url, data=form, headers={"Authorization": self._token},
                timeout=ClientTimeout(total=120), allow_redirects=False,
            ) as response:
                if not 200 <= response.status < 300:
                    raise MaxHTTPError(response.status)
                result = await response.json(content_type=None)
        except (ClientError, TimeoutError, asyncio.TimeoutError, ValueError):
            raise MaxAPIError("Не удалось загрузить изображение в MAX") from None
        photos = result.get("photos") if isinstance(result, dict) else None
        if isinstance(photos, dict):
            for photo in photos.values():
                token = photo.get("token") if isinstance(photo, dict) else None
                if isinstance(token, str) and token:
                    return token
        raise MaxAPIError("MAX не подтвердил загрузку изображения")

    async def reading_attachment(self, png: bytes, filename: str, photos: bool) -> dict:
        if photos:
            return {"type": "image", "payload": {"token": await self.upload_image(png)}}
        slot = await self.request("POST", "/uploads", params={"type": "file"})
        url = slot.get("url")
        if not isinstance(url, str):
            raise MaxAPIError("MAX не вернул адрес загрузки")
        target = urlsplit(url)
        if (target.scheme != "https" or target.hostname not in {"fu.oneme.ru", "omu.okcdn.ru"}
                or target.port not in (443, None) or target.username is not None):
            raise MaxAPIError("Проверьте адрес загрузки MAX")
        form = FormData()
        form.add_field("data", png, filename=filename, content_type="image/png")
        async with self._session.post(
            url, data=form,
            timeout=ClientTimeout(total=90), allow_redirects=False,
        ) as response:
            if response.status != 200:
                raise MaxHTTPError(response.status)
            data = await response.json(content_type=None)
        token = data.get("token")
        if not isinstance(token, str) or not token:
            raise MaxAPIError("MAX не подтвердил загрузку файла")
        return {"type": "file", "payload": {"token": token}}

    async def send_message(
        self, chat_id: int, text: str, *, is_current: Callable[[], bool], image_token: str | None = None,
        html: bool = False, attachments: list[dict] | None = None,
    ) -> str | bool:
        loop = asyncio.get_running_loop()
        while (delay := self._next_send.get(chat_id, 0) - loop.time()) > 0:
            await asyncio.sleep(delay)
        if not is_current():
            return False
        # MAX принимает до двух сообщений в секунду в один чат.
        self._next_send[chat_id] = loop.time() + 0.51
        if not html and "\x00WEB:" in text:
            text = escape_rich_text(plain_text(text, keep_web=True))
            html = True
        body = {"text": text}
        if html:
            body["format"] = "html"
        if attachments:
            body["attachments"] = attachments
        if image_token:
            body["attachments"] = [{"type": "image", "payload": {"token": image_token}}]
        result = await self.request(
            "POST", "/messages",
            params={"chat_id": str(chat_id), "disable_link_preview": "true"},
            json=body,
        )
        if not isinstance(result.get("message"), dict):
            raise MaxAPIError("MAX не подтвердил отправку сообщения")
        # A confirmed POST without a usable mid must not be sent twice.
        content = result["message"].get("body")
        mid = content.get("mid") if isinstance(content, dict) else None
        return mid if isinstance(mid, str) and mid.strip() else True

    async def delete_message(self, message_id: str) -> bool:
        result = await self.request("DELETE", "/messages", params={"message_id": message_id})
        if result.get("success") is not True:
            if result.get("code") in ("not.found", "message.not.found"):
                raise MaxHTTPError(404)
            if result.get("code") in ("chat.denied", "access.denied"):
                raise MaxHTTPError(403)
            raise MaxAPIError("MAX не подтвердил удаление сообщения")
        return True

    async def is_group_admin(self, chat_id: int, user_id: int) -> bool:
        # MAX разрешает читать этот список только боту-администратору.
        try:
            result = await self.request("GET", f"/chats/{chat_id}/members/admins")
        except MaxHTTPError as exc:
            if exc.status in {403, 404}:
                return False
            raise
        members = result.get("members")
        if not isinstance(members, list):
            raise MaxAPIError("MAX не вернул список администраторов")
        return any(
            member.get("user_id") == user_id and not member.get("is_bot")
            for member in members if isinstance(member, dict)
        )

    async def deliver(self, registry, logger, *, service_id=None) -> bool:
        """Drain each chat in order, independently of other chats."""
        registry.flush_max_receipts()
        chats = dict.fromkeys(item["chat_id"] for item in registry.pending_max_messages(service_id))

        async def deliver_chat(chat_id):
            if service_id is not None:
                return await self._deliver_chat(registry, logger, chat_id)
            async with self._background_chat_slots:
                return await self._deliver_chat(registry, logger, chat_id)

        return all(await asyncio.gather(*(deliver_chat(chat_id) for chat_id in chats)))

    async def _deliver_chat(self, registry, logger, chat_id) -> bool:
        delivered = True
        async with self._chat_locks.setdefault(chat_id, asyncio.Lock()):
            for item in registry.pending_max_messages(chat_id=chat_id):
                manual = item["event_key"].startswith("manual:")
                if manual and item["id"] in registry.pending_manual_max_receipts:
                    return False
                index = item["next_part"]
                try:
                    if item["replacement_json"] is not None:
                        from .schedule_plan import render_max_replacement

                        parts = render_max_replacement(
                            registry, item["service_id"], json.loads(item["replacement_json"]),
                        )
                        registry.set_max_message_parts(item["id"], parts)
                    else:
                        parts = json.loads(item["parts_json"])
                    for index in range(item["next_part"], len(parts)):
                        options = {}
                        if item["image_part"] == index:
                            token = item["image_token"]
                            if not token:
                                png = registry.max_image_data(item["id"])
                                if png is None:
                                    return False
                                token = await self.upload_image(png)
                                registry.save_max_image_token(item["id"], token)
                            options["image_token"] = token
                        text = parts[index]
                        if item["event_key"].startswith("schedule:") and has_italic(text):
                            text = escape_rich_text(text)
                            options["html"] = True
                        receipt = await self.send_message(
                            chat_id, text, **options,
                            is_current=lambda: registry.max_message_pending(item["id"], chat_id),
                        )
                        if not receipt:
                            delivered = False
                            break
                        if not manual:
                            registry.advance_max_message(item["id"])
                            continue
                        sent_at = datetime.now(timezone.utc)
                        mid = receipt if isinstance(receipt, str) else None
                        registry.pending_manual_max_receipts[item["id"]] = (index, mid, sent_at)
                        for attempt in range(3):
                            try:
                                registry.advance_max_message(
                                    item["id"], index=index, sent_at=sent_at,
                                    mid=mid,
                                )
                                break
                            except sqlite3.Error as exc:
                                if attempt == 2 or not isinstance(exc, sqlite3.OperationalError):
                                    logger.warning("Запись подтверждения ручной отправки MAX отложена")
                                    return False
                                await asyncio.sleep(0.1 * (attempt + 1))
                except MaxAPIError as exc:
                    reason = max_failure_reason(exc)
                    logger.warning("Сообщение MAX для %s: %s", item["service_id"], reason)
                    if isinstance(exc, MaxHTTPError) and exc.permanent:
                        registry.reject_max_message(item["id"], reason=reason)
                        delivered = False
                    else:
                        if manual:
                            registry.retry_manual_max_reminder(item["id"], index, reason)
                        return False
                except Exception as exc:
                    if manual:
                        registry.retry_manual_max_reminder(item["id"], index, max_failure_reason(exc))
                    logger.error(
                        "Не удалось обработать сообщение MAX %s для %s (%s)",
                        item["id"], item["service_id"], type(exc).__name__,
                    )
                    return False
        return delivered


async def handle_update(registry, client, update):
    if not isinstance(update, dict) or update.get("update_type") != "message_created":
        return
    message = update.get("message")
    if not isinstance(message, dict):
        return
    recipient, sender, body = (message.get(field) for field in ("recipient", "sender", "body"))
    if not all(isinstance(value, dict) for value in (recipient, sender, body)):
        return
    chat_id, user_id, text = recipient.get("chat_id"), sender.get("user_id"), body.get("text")
    if (
        recipient.get("chat_type") != "chat"
        or type(chat_id) is not int or not chat_id or not -(2**63) <= chat_id < 2**63
        or type(user_id) is not int or sender.get("is_bot")
        or not isinstance(text, str)
    ):
        return
    command = LINK_COMMAND.fullmatch(text.strip())
    if not command:
        return
    code = command[1]
    if not registry.has_max_link_code(code):
        return
    if await client.is_group_admin(chat_id, user_id):
        chat = await client.request("GET", f"/chats/{chat_id}")
        if chat.get("type") == "chat":
            title = chat.get("title")
            registry.redeem_max_link_code(
                code, chat_id, title[:150] if isinstance(title, str) and title else "Групповой чат",
            )


async def poll_updates(registry, client, account_key, logger):
    delay = 1
    page = None
    connected = False
    while True:
        try:
            if page is None:
                marker = registry.max_poll_marker(account_key)
                params = {"types": "message_created", "timeout": "30"}
                if marker is not None:
                    params["marker"] = str(marker)
                result = await client.request("GET", "/updates", params=params, timeout_seconds=45)
                following = result.get("marker")
                if not isinstance(result.get("updates"), list) or (
                    following is not None and
                    (type(following) is not int or not -(2**63) <= following < 2**63)
                ):
                    raise MaxAPIError("Некорректная страница событий MAX")
                page = result
            # Keep even the initial page on a temporary processing or SQLite error:
            # GET without a marker returns the latest update.
            for update in page["updates"]:
                try:
                    await handle_update(registry, client, update)
                except MaxHTTPError as exc:
                    if not exc.permanent:
                        raise
                    logger.warning("Событие MAX пропущено: %s", exc)
            if following is not None and marker != following:
                registry.save_max_poll_marker(account_key, following)
            if not connected:
                logger.info("MAX polling: получена страница событий")
                connected = True
            page = None
            delay = 1
        except Exception as exc:
            reason = exc if isinstance(exc, MaxAPIError) else type(exc).__name__
            logger.warning("Сбой polling MAX (%s), повтор через %s с", reason, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


def webhook_app(registry, client: MaxClient, secret: str, logger) -> web.Application:
    async def webhook(request: web.Request) -> web.Response:
        supplied = request.headers.get("X-Max-Bot-Api-Secret", "")
        if not secret or not hmac.compare_digest(supplied.encode(), secret.encode()):
            raise web.HTTPForbidden()
        try:
            update = await request.json()
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest() from None
        try:
            await handle_update(registry, client, update)
        except MaxAPIError:
            logger.warning("Не удалось проверить администратора чата MAX")
            raise web.HTTPServiceUnavailable() from None
        return web.Response()

    app = web.Application(client_max_size=128 * 1024, logger=logger)
    app.router.add_post(WEBHOOK_PATH, webhook)
    return app


@asynccontextmanager
async def max_runtime(registry, credentials, logger):
    mode = credentials.max_update_mode
    if mode not in {"polling", "webhook"}:
        raise MaxAPIError("MAX_UPDATE_MODE: укажите webhook или polling")
    connector = None
    if credentials.max_ca_file:
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=credentials.max_ca_file)
        connector = TCPConnector(ssl=context)
    async with ClientSession(connector=connector) as session:
        client = MaxClient(credentials.max_bot_token, session)
        if mode == "polling":
            key = hashlib.sha256(credentials.max_bot_token.encode()).hexdigest()
            task = asyncio.create_task(poll_updates(registry, client, key, logger))
            try:
                yield client
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            return
        secret = credentials.max_webhook_secret
        if not secret or not re.fullmatch(r"[A-Za-z0-9_-]{5,256}", secret):
            raise MaxAPIError("Для MAX_BOT_TOKEN задайте подходящий MAX_WEBHOOK_SECRET")
        try:
            port = int(credentials.max_webhook_port)
        except ValueError:
            port = 0
        if not 1 <= port <= 65535:
            raise MaxAPIError("MAX_WEBHOOK_PORT должен быть от 1 до 65535")
        runner = web.AppRunner(
            webhook_app(registry, client, secret, logger),
            access_log=None,
        )
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", port).start()
            yield client
        finally:
            await runner.cleanup()

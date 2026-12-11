"""MAX group delivery and the authenticated /here webhook."""

import asyncio
import hmac
import json
import re
from collections.abc import Callable
from contextlib import asynccontextmanager

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from .ui import plain_text, screen_text_chunks

API_URL = "https://platform-api2.max.ru"
WEBHOOK_PATH = "/max/webhook"
MAX_REMINDER_PART_UNITS = 3900
LINK_COMMAND = re.compile(r"/here\s+([A-Za-z0-9_-]{16})")


class MaxAPIError(RuntimeError):
    pass


class MaxHTTPError(MaxAPIError):
    def __init__(self, status: int):
        super().__init__(f"MAX HTTP {status}")
        self.status = status

    @property
    def permanent(self) -> bool:
        # Авторизация, доступ и ограничение частоты могут восстановиться.
        return 400 <= self.status < 500 and self.status not in {401, 403, 408, 425, 429}


def message_parts(text: str) -> list[str]:
    return screen_text_chunks(plain_text(text), limit=4000)


def reminder_message_parts(text: str) -> list[str]:
    # Use the same boundaries when rendering a correction and leave room for its heading.
    return screen_text_chunks(plain_text(text), limit=MAX_REMINDER_PART_UNITS)


class MaxClient:
    def __init__(self, token: str, session: ClientSession):
        self._token = token
        self._session = session
        self._chat_locks: dict[int, asyncio.Lock] = {}
        self._background_chat_slots = asyncio.Semaphore(4)
        self._next_send: dict[int, float] = {}

    async def request(self, method, path, **kwargs):
        try:
            async with self._session.request(
                method, API_URL + path, headers={"Authorization": self._token},
                timeout=ClientTimeout(total=10), allow_redirects=False, **kwargs,
            ) as response:
                if not 200 <= response.status < 300:
                    raise MaxHTTPError(response.status)
                result = await response.json()
                if not isinstance(result, dict):
                    raise MaxAPIError("Некорректный ответ MAX")
                return result
        except (ClientError, TimeoutError, ValueError):
            raise MaxAPIError("Ошибка запроса к MAX") from None

    async def send_message(
        self, chat_id: int, text: str, *, is_current: Callable[[], bool],
    ) -> bool:
        loop = asyncio.get_running_loop()
        while (delay := self._next_send.get(chat_id, 0) - loop.time()) > 0:
            await asyncio.sleep(delay)
        if not is_current():
            return False
        # MAX принимает до двух сообщений в секунду в один чат.
        self._next_send[chat_id] = loop.time() + 0.51
        result = await self.request(
            "POST", "/messages", params={"chat_id": str(chat_id)}, json={"text": text},
        )
        if not isinstance(result.get("message"), dict):
            raise MaxAPIError("MAX не подтвердил отправку сообщения")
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
                try:
                    if item["replacement_json"] is not None:
                        from .schedule_plan import render_max_replacement

                        parts = render_max_replacement(
                            registry, item["service_id"], json.loads(item["replacement_json"]),
                        )
                        registry.set_max_message_parts(item["id"], parts)
                    else:
                        parts = json.loads(item["parts_json"])
                    for part in parts[item["next_part"]:]:
                        if not await self.send_message(
                            chat_id, part,
                            is_current=lambda: registry.max_message_pending(item["id"], chat_id),
                        ):
                            delivered = False
                            break
                        registry.advance_max_message(item["id"])
                except MaxAPIError as exc:
                    logger.warning("Сообщение MAX для %s: %s", item["service_id"], exc)
                    if isinstance(exc, MaxHTTPError) and exc.permanent:
                        registry.reject_max_message(item["id"])
                        delivered = False
                    else:
                        return False
                except Exception as exc:
                    logger.error(
                        "Не удалось обработать сообщение MAX %s для %s (%s)",
                        item["id"], item["service_id"], type(exc).__name__,
                    )
                    return False
        return delivered


def webhook_app(registry, client: MaxClient, secret: str, logger) -> web.Application:
    async def webhook(request: web.Request) -> web.Response:
        supplied = request.headers.get("X-Max-Bot-Api-Secret", "")
        if not secret or not hmac.compare_digest(supplied.encode(), secret.encode()):
            raise web.HTTPForbidden()
        try:
            update = await request.json()
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest() from None
        if not isinstance(update, dict) or update.get("update_type") != "message_created":
            return web.Response()
        message = update.get("message")
        if not isinstance(message, dict):
            return web.Response()
        recipient, sender, body = (message.get(field) for field in ("recipient", "sender", "body"))
        if not all(isinstance(value, dict) for value in (recipient, sender, body)):
            return web.Response()
        chat_id, user_id, text = recipient.get("chat_id"), sender.get("user_id"), body.get("text")
        if (
            recipient.get("chat_type") != "chat"
            or type(chat_id) is not int or not chat_id or not -(2**63) <= chat_id < 2**63
            or type(user_id) is not int or sender.get("is_bot")
            or not isinstance(text, str)
        ):
            return web.Response()
        command = LINK_COMMAND.fullmatch(text.strip())
        if not command:
            return web.Response()
        code = command[1]
        if not registry.has_max_link_code(code):
            return web.Response()
        try:
            if await client.is_group_admin(chat_id, user_id):
                chat = await client.request("GET", f"/chats/{chat_id}")
                if chat.get("type") == "chat":
                    title = chat.get("title")
                    registry.redeem_max_link_code(
                        code, chat_id, title[:150] if isinstance(title, str) and title else "Групповой чат",
                    )
        except MaxAPIError:
            logger.warning("Не удалось проверить администратора чата MAX")
            raise web.HTTPServiceUnavailable() from None
        return web.Response()

    app = web.Application(client_max_size=128 * 1024, logger=logger)
    app.router.add_post(WEBHOOK_PATH, webhook)
    return app


@asynccontextmanager
async def max_runtime(registry, credentials, logger):
    secret = credentials.max_webhook_secret
    if not secret or not re.fullmatch(r"[A-Za-z0-9_-]{5,256}", secret):
        raise MaxAPIError("Для MAX_BOT_TOKEN задайте подходящий MAX_WEBHOOK_SECRET")
    try:
        port = int(credentials.max_webhook_port)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise MaxAPIError("MAX_WEBHOOK_PORT должен быть от 1 до 65535")

    async with ClientSession() as session:
        client = MaxClient(credentials.max_bot_token, session)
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

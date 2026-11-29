"""Приём обновлений Telegram через локальный HTTP-сервер за HTTPS-прокси."""
import asyncio
import signal
from urllib.parse import urlsplit

from aiohttp import web
from aiogram.exceptions import (
    TelegramNetworkError, TelegramRetryAfter, TelegramServerError,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler


async def _register(bot, dispatcher, config, logger):
    delay = 5
    while True:
        try:
            await bot.me()
            registered = await bot.set_webhook(
                url=config.url,
                secret_token=config.secret,
                max_connections=1,
                allowed_updates=dispatcher.resolve_used_update_types(),
                drop_pending_updates=False,
            )
            if not registered:
                raise RuntimeError("Telegram не зарегистрировал webhook.")
            logger.info("Telegram webhook зарегистрирован")
            return
        except (TelegramNetworkError, TelegramRetryAfter, TelegramServerError) as exc:
            logger.warning("Регистрация webhook отложена: %s", type(exc).__name__)
            await asyncio.sleep(max(delay, getattr(exc, "retry_after", 0)))
            delay = min(delay * 2, 300)


class UpdateHandler(SimpleRequestHandler):
    def verify_secret(self, telegram_secret_token, bot):
        return telegram_secret_token.isascii() and super().verify_secret(
            telegram_secret_token, bot,
        )

    async def close(self):
        # Сессия принадлежит основному процессу и нужна его планировщику.
        pass


async def run_webhook(bot, dispatcher, config, logger, *, on_registered):
    app = web.Application()
    UpdateHandler(
        dispatcher, bot, secret_token=config.secret, handle_in_background=False,
    ).register(app, path=urlsplit(config.url).path)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=25)
    loop = asyncio.get_running_loop()
    stopped = asyncio.Event()
    signals = (signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        loop.add_signal_handler(sig, stopped.set)
    registration = stop_wait = None

    async def register_and_configure():
        await _register(bot, dispatcher, config, logger)
        await on_registered()

    try:
        await dispatcher.emit_startup(bot=bot)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", config.port).start()
        registration = asyncio.create_task(register_and_configure())
        stop_wait = asyncio.create_task(stopped.wait())
        done, _ = await asyncio.wait(
            (registration, stop_wait), return_when=asyncio.FIRST_COMPLETED,
        )
        if registration in done:
            registration.result()
            await stop_wait
    finally:
        for task in (registration, stop_wait):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        try:
            await runner.cleanup()
        finally:
            try:
                await dispatcher.emit_shutdown(bot=bot)
            finally:
                for sig in signals:
                    loop.remove_signal_handler(sig)

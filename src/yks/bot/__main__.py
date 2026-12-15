from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from typing import Any

from yks.bot.client import YKSBot
from yks.bot.web import start_web
from yks.config import Settings, get_settings
from yks.db import Database
from yks.log import setup_logging

log = logging.getLogger("yks")


def _log_unhandled(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
    # Equivalent of the TS bot's process-level `unhandledRejection` listener.
    log.error(
        "Unhandled error in event loop: %s",
        context.get("message"),
        exc_info=context.get("exception"),
    )


async def run(settings: Settings) -> None:
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(_log_unhandled)
    # The bot is PID 1 in Docker, which ignores SIGTERM unless the process handles it. Cancelling
    # this task unwinds the `finally` blocks below, so everything is closed before exiting.
    main_task = asyncio.current_task()
    assert main_task is not None
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):  # not available on Windows
            loop.add_signal_handler(sig, main_task.cancel)
    try:
        await _serve(settings)
    except asyncio.CancelledError:
        log.info("Shutting down.")
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError):
                loop.remove_signal_handler(sig)


async def _serve(settings: Settings) -> None:
    db = Database(settings.database_url)
    try:
        await db.ping()
        log.info("Connected to the database.")
        async with YKSBot(settings, db) as bot:
            web_runner = await start_web(bot, settings.port)
            try:
                await bot.start(settings.auth_token)
            finally:
                await web_runner.cleanup()
    finally:
        await db.dispose()


def main() -> None:
    settings = get_settings()
    setup_logging(settings.log_level)
    if not settings.auth_token:
        raise SystemExit("AUTH_TOKEN is not set.")
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run(settings))


if __name__ == "__main__":
    main()

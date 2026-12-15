"""The bot process: SIGTERM (what `docker stop` sends) shuts it down cleanly and quickly."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from types import SimpleNamespace
from typing import Any

import pytest

from yks.bot import __main__ as entry
from yks.bot.client import YKSBot
from yks.config import Settings


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
async def test_signal_shuts_down_cleanly(
    sig: signal.Signals, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[str] = []
    started = asyncio.Event()

    class FakeDatabase:
        def __init__(self, url: str) -> None:
            pass

        async def ping(self) -> bool:
            return True

        async def dispose(self) -> None:
            events.append("db.dispose")

    async def start(self: YKSBot, token: str) -> None:  # stands in for the Discord login
        started.set()
        await asyncio.Event().wait()

    original_close = YKSBot.close

    async def close(self: YKSBot) -> None:
        events.append("bot.close")
        await original_close(self)

    async def start_web(bot: YKSBot, port: int) -> Any:
        async def cleanup() -> None:
            events.append("web.cleanup")

        return SimpleNamespace(cleanup=cleanup)

    monkeypatch.setattr(entry, "Database", FakeDatabase)
    monkeypatch.setattr(entry, "start_web", start_web)
    monkeypatch.setattr(YKSBot, "start", start)
    monkeypatch.setattr(YKSBot, "close", close)
    settings = Settings(_env_file=None, auth_token="x")

    with caplog.at_level(logging.INFO, logger="yks"):
        task = asyncio.create_task(entry.run(settings))
        await asyncio.wait_for(started.wait(), 5)
        os.kill(os.getpid(), sig)
        await asyncio.wait_for(task, 5)  # returns, rather than raising CancelledError

    assert events == ["web.cleanup", "bot.close", "db.dispose"]
    assert "Shutting down." in caplog.messages

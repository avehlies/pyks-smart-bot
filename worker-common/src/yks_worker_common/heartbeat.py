"""The heartbeat file the Docker healthcheck reads."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

from yks_worker_common.config import BaseWorkerSettings

log = logging.getLogger(__name__)


async def beat(path: Path, healthy: Callable[[], Awaitable[bool]]) -> bool:
    """Touch `path` if `healthy()` says so. Returns whether it did; never raises."""
    try:
        if not await healthy():
            return False
        await asyncio.to_thread(path.touch)
    except OSError as exc:  # can't write the file: say so, and let the check fail
        log.warning("Could not write the heartbeat file: %s", exc)
        return False
    except Exception:  # the loop must outlive any one failure
        log.exception("Heartbeat failed")
        return False
    return True


@contextlib.asynccontextmanager
async def heartbeat(
    settings: BaseWorkerSettings, healthy: Callable[[], Awaitable[bool]]
) -> AsyncIterator[None]:
    """Beat every HEARTBEAT_INTERVAL_SECONDS while the block runs; remove the file after, since
    a stopped worker isn't healthy."""
    path = Path(settings.heartbeat_file)

    async def loop() -> None:
        while True:
            await beat(path, healthy)
            await asyncio.sleep(settings.heartbeat_interval_seconds)

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        with contextlib.suppress(OSError):
            await asyncio.to_thread(path.unlink, missing_ok=True)

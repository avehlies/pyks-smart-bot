"""Entry point: `yks-short-worker`."""

from __future__ import annotations

import asyncio
import contextlib

import asyncpg
import httpx
from yks_worker_common.runtime import run_until_stopped, setup_logging

from yks_short_worker.config import WorkerSettings, get_settings
from yks_short_worker.store import ShortStore
from yks_short_worker.worker import Worker
from yks_short_worker.youtube import YouTube


async def run(settings: WorkerSettings) -> None:
    # command_timeout: a query that hangs (e.g. a dropped connection) raises instead of stalling.
    pool = await asyncpg.create_pool(
        settings.database_url, min_size=1, max_size=2, command_timeout=60
    )
    http = httpx.AsyncClient(timeout=30.0, follow_redirects=True)
    worker = Worker(
        store=ShortStore(pool),
        youtube=YouTube(
            http, handle=settings.youtube_handle, channel_id=settings.youtube_channel_id
        ),
        settings=settings,
    )
    try:
        await run_until_stopped(worker.run())
    finally:
        await http.aclose()
        await pool.close()


def main() -> None:
    settings = get_settings()
    setup_logging(settings.log_level)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run(settings))


if __name__ == "__main__":
    main()

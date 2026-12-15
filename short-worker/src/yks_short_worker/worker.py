"""The worker loop: every SCAN_INTERVAL_MINUTES, scan YouTube and record what's there.

Posting new shorts in Discord is the bot's job (it polls the table); this app never talks to
Discord.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from yks_worker_common.heartbeat import heartbeat

from yks_short_worker.config import WorkerSettings
from yks_short_worker.store import Recorded, ShortStore
from yks_short_worker.youtube import ScanError, YouTube

log = logging.getLogger(__name__)


class Worker:
    def __init__(self, *, store: ShortStore, youtube: YouTube, settings: WorkerSettings) -> None:
        self.store = store
        self.youtube = youtube
        self.settings = settings

    async def scan_once(self) -> Recorded:
        try:
            shorts = await self.youtube.scan()
        except ScanError as exc:
            log.error("YouTube scan failed: %s", exc)
            shorts = []
        recorded = await self.store.record(
            shorts, max_age=timedelta(hours=self.settings.announce_max_age_hours)
        )
        if recorded.new:
            log.info("Found %d new short(s): %s", len(recorded.new), ", ".join(recorded.new))
        if recorded.skipped:
            log.info("Marked %d short(s) as not to be posted (old or undated).", recorded.skipped)
        return recorded

    async def run(self) -> None:
        log.info(
            "Short worker ready; scanning @%s every %g minutes.",
            self.settings.youtube_handle,
            self.settings.scan_interval_minutes,
        )
        async with heartbeat(self.settings, self.healthy):
            while True:
                try:
                    await self.scan_once()
                except Exception:  # the database had a hiccup: try again next time
                    log.exception("Scan failed")
                await asyncio.sleep(self.settings.scan_interval_minutes * 60)

    async def healthy(self) -> bool:
        """Does the database answer? YouTube being down doesn't count against the worker."""
        try:
            return await self.store.ping()
        except Exception as exc:
            log.warning("Heartbeat: database check failed: %s", exc)
            return False

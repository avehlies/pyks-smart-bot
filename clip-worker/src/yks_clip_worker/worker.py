"""The worker loop: wait for clips, then refresh URL -> download -> transcribe -> store."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import tempfile
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path

import asyncpg
import httpx

from yks_clip_worker.config import WorkerSettings
from yks_clip_worker.discord_api import DiscordAPI, DiscordError, DiscordUnavailable
from yks_clip_worker.media import TEMP_PREFIX, DownloadError, download, link_is_fresh
from yks_clip_worker.queue import NOTIFY_CHANNEL, ClipQueue, Job
from yks_clip_worker.transcriber import ModelUnavailable, Transcriber

log = logging.getLogger(__name__)

# How long to wait after the 1st, 2nd, ... outage in a row; the last one repeats.
OUTAGE_DELAYS = (60.0, 120.0, 240.0, 480.0, 900.0)


class Outage(Exception):
    """Something every clip depends on is down (Discord, our token, the model). The clip in hand
    isn't at fault: it's handed back without using an attempt, and the worker waits."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after  # seconds Discord asked us to wait, if it did


class Worker:
    def __init__(
        self,
        *,
        queue: ClipQueue,
        discord: DiscordAPI,
        http: httpx.AsyncClient,
        transcriber: Transcriber,
        settings: WorkerSettings,
    ) -> None:
        self.queue = queue
        self.discord = discord
        self.http = http
        self.transcriber = transcriber
        self.settings = settings
        self._wake = asyncio.Event()
        self._busy_since: float | None = None  # when the clip in hand was claimed
        self._outages = 0  # in a row, for the wait
        self.outage_delays = OUTAGE_DELAYS
        self._last_reclaim = time.monotonic()
        self.reclaim_interval = 60.0  # seconds between looks for abandoned clips
        self.lease_renew_seconds = 60.0  # seconds between renewals of the claim on a clip

    def wake(self, *_: object) -> None:
        """asyncpg NOTIFY callback (connection, pid, channel, payload)."""
        self._wake.set()

    async def _claim(self) -> Job | None:
        """The next new clip; failing that, an old clip to re-transcribe with this model."""
        job = await self.queue.claim()
        if job is None and self.settings.retranscribe:
            job = await self.queue.claim_redo(
                max_attempts=self.settings.max_attempts,
                stale_after=timedelta(minutes=self.settings.stale_after_minutes),
            )
        return job

    async def process_one(self) -> bool:
        """Handle the next ready clip. Returns False if the queue was empty. Raises Outage
        (after handing the clip back) if Discord or the model is down."""
        job = await self._claim()
        if job is None:
            return False
        log.info(
            "%s clip %s (%s), attempt %d",
            "Re-transcribing" if job.redo else "Transcribing",
            job.id,
            job.filename,
            job.attempts,
        )
        self._busy_since = time.monotonic()
        try:
            renewer = asyncio.create_task(self._renew_lease(job))
            try:
                await self._process(job)
            finally:
                renewer.cancel()
                await asyncio.gather(renewer, return_exceptions=True)
        except (asyncio.CancelledError, Outage):
            if not await asyncio.shield(self.queue.release(job)):
                self._claim_lost(job)
            raise
        except Exception as exc:  # anything unexpected: count it as a failed attempt
            log.exception("Clip %s failed", job.id)
            await self._fail(job, f"{type(exc).__name__}: {exc}")
        finally:
            self._busy_since = None
        return True

    def _claim_lost(self, job: Job) -> None:
        log.warning(
            "Clip %s: no longer ours (reclaimed by another worker?); dropping our result.", job.id
        )

    async def _fail(self, job: Job, error: str, *, permanent: bool = False) -> str | None:
        status = await self.queue.fail(
            job, error, max_attempts=self.settings.max_attempts, permanent=permanent
        )
        if status is None:
            self._claim_lost(job)
        return status

    async def _renew_lease(self, job: Job) -> None:
        """While a clip is worked on, renew the claim so it isn't reclaimed as abandoned. A failed
        renewal (a database hiccup) is logged and tried again next time."""
        every = min(self.lease_renew_seconds, self.settings.stale_after_minutes * 20)
        while True:
            await asyncio.sleep(every)
            try:
                if not await self.queue.renew(job):
                    self._claim_lost(job)
            except Exception as exc:
                log.warning("Clip %s: couldn't renew its claim (%r); will try again.", job.id, exc)

    async def _probe_discord(self, problem: str) -> None:
        """A request failed in a way that may be Discord's fault or this clip's alone (a 5xx on
        one message). Ask Discord for something else: if that fails too, it's an outage."""
        try:
            await self.discord.check()
        except DiscordUnavailable as exc:
            raise Outage(f"{problem}; {exc}", retry_after=exc.retry_after) from exc

    async def _process(self, job: Job) -> None:
        with tempfile.TemporaryDirectory(prefix=TEMP_PREFIX) as tmp:
            try:
                path = await self._download(job, Path(tmp))
            except DownloadError as exc:
                if exc.transient:
                    await self._probe_discord(str(exc))
                status = await self._fail(job, str(exc), permanent=exc.permanent)
                log.warning("Clip %s: %s (%s)", job.id, exc, status)
                return
            if path is None:
                return  # already recorded (deleted, or a Discord API error)
            try:
                text = await self.transcriber.transcribe(path)
            except ModelUnavailable as exc:
                raise Outage(str(exc)) from exc
        if not await self.queue.complete(job, text):
            self._claim_lost(job)
            return
        log.info("Clip %s done: %d characters", job.id, len(text))
        if job.redo:
            log.info(
                "Clip %s re-transcribed (%s -> %s)\n  before: %s\n  after:  %s",
                job.id,
                job.old_model,
                self.queue.model,
                job.old_transcription or "(empty)",
                text or "(empty)",
            )

    async def _download(self, job: Job, directory: Path) -> Path | None:
        """Download the clip. Returns None if the job was already recorded as deleted/failed.

        The stored CDN link is used as is while its signature is still valid (most clips are
        transcribed minutes after they're posted), which saves a Discord API call per clip. The
        message is only fetched for a fresh link when the stored one has expired or is refused.
        """
        max_bytes = self.settings.max_download_mb * 1024 * 1024
        if link_is_fresh(job.url):
            try:
                return await download(self.http, job.url, directory, max_bytes=max_bytes)
            except DownloadError as exc:
                if not exc.gone:
                    raise
                log.info("Clip %s: stored link refused (%s); refreshing it.", job.id, exc)

        try:
            url = await self.discord.fresh_attachment_url(
                job.channel_id, job.message_id, job.attachment_id
            )
        except DiscordUnavailable as exc:
            if exc.retry_after is not None:  # told to wait: that's for every clip
                raise Outage(str(exc), retry_after=exc.retry_after) from exc
            await self._probe_discord(str(exc))  # still up for other requests: this clip's own
            status = await self._fail(job, str(exc))
            log.warning("Clip %s: Discord API error (%s): %s", job.id, status, exc)
            return None
        except (DiscordError, httpx.HTTPError) as exc:
            status = await self._fail(job, str(exc))
            log.warning("Clip %s: Discord API error (%s): %s", job.id, status, exc)
            return None
        if url is None:
            log.info("Clip %s: message or attachment deleted; skipping.", job.id)
            if not await self.queue.mark_deleted(job):
                self._claim_lost(job)
            return None
        if url != job.url and not await self.queue.update_url(job, url):
            self._claim_lost(job)
            return None
        return await download(self.http, url, directory, max_bytes=max_bytes)

    async def _reclaim(self) -> None:
        """Put back clips whose worker died (or mark them failed if they keep killing it)."""
        self._last_reclaim = time.monotonic()
        reclaimed = await self.queue.reclaim_stale(
            timedelta(minutes=self.settings.stale_after_minutes),
            max_attempts=self.settings.max_attempts,
        )
        if reclaimed.requeued:
            log.info("Put %d stuck clip(s) back in the queue.", reclaimed.requeued)
        if reclaimed.failed:
            log.warning("Marked %d stuck clip(s) as failed (out of attempts).", reclaimed.failed)

    async def drain(self) -> int:
        """Process clips until none are ready. Returns how many were handled. Raises Outage."""
        handled = 0
        while True:
            # A long backlog mustn't keep a dead worker's clip waiting until the end.
            if time.monotonic() - self._last_reclaim >= self.reclaim_interval:
                await self._reclaim()
            if not await self.process_one():
                return handled
            handled += 1
            self._outages = 0  # something worked: whatever was down is back

    def _stall_limit(self) -> float:
        return self.settings.transcribe_timeout_seconds + self.settings.stall_margin_seconds

    def stalled(self) -> bool:
        """Has the worker been stuck on one clip for much longer than any clip should take?
        Waiting for work, or out an outage, doesn't count."""
        if self.settings.transcribe_timeout_seconds <= 0 or self._busy_since is None:
            return False  # no limit on a clip (so no way to tell), or not on one
        return time.monotonic() - self._busy_since > self._stall_limit()

    async def beat(self) -> bool:
        """Touch the heartbeat file if the worker is healthy. Returns whether it did."""
        if self.stalled():
            log.warning("No progress for over %.0fs; not reporting healthy.", self._stall_limit())
            return False
        try:
            await asyncio.wait_for(self.queue.ping(), timeout=10)
        except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
            log.warning("Database check failed (%r); not reporting healthy.", exc)
            return False
        self._touch_heartbeat()
        return True

    # A file in /tmp: these are too quick to bother a thread with.
    def _touch_heartbeat(self) -> None:
        Path(self.settings.heartbeat_file).touch()

    def _remove_heartbeat(self) -> None:
        with contextlib.suppress(OSError):
            Path(self.settings.heartbeat_file).unlink(missing_ok=True)

    async def heartbeat(self) -> None:
        """Run `beat` every HEARTBEAT_INTERVAL_SECONDS, for the Docker healthcheck."""
        while True:
            try:
                await self.beat()
            except OSError as exc:  # can't write the file
                log.warning("Could not write the heartbeat file: %s", exc)
            await asyncio.sleep(self.settings.heartbeat_interval_seconds)

    def _outage_wait(self, outage: Outage) -> float:
        """Seconds to wait: 1, 2, 4, 8 minutes, then 15, or longer if Discord said so."""
        delays = self.outage_delays
        wait = delays[min(self._outages, len(delays) - 1)]
        self._outages += 1
        return max(wait, outage.retry_after or 0.0)

    async def _listen(self, conn: asyncpg.Connection) -> None:
        await conn.add_listener(NOTIFY_CHANNEL, self.wake)
        conn.add_termination_listener(self._connection_lost)

    def _connection_lost(self, _conn: asyncpg.Connection) -> None:
        self._wake.set()  # so the loop notices now, not after the poll interval

    async def run(self, connect: Callable[[], Awaitable[asyncpg.Connection]]) -> None:
        """Run forever: drain the queue, then sleep until NOTIFY or the poll interval.

        `connect` opens the LISTEN connection; it's called again if Postgres drops it. If that
        fails, the error ends the worker and Docker restarts it."""
        listen_conn = await connect()
        try:
            await self._listen(listen_conn)
            log.info("Clip worker ready; queue: %s", await self.queue.counts())
            if self.settings.retranscribe and (
                backlog := await self.queue.redo_backlog(max_attempts=self.settings.max_attempts)
            ):
                log.info("%d clip(s) to re-transcribe with %s.", backlog, self.queue.model)
            heartbeat = asyncio.create_task(self.heartbeat())
            try:
                while True:
                    self._wake.clear()
                    if listen_conn.is_closed():
                        log.warning("The LISTEN connection was lost; reconnecting.")
                        listen_conn = await connect()
                        await self._listen(listen_conn)
                    try:
                        await self._reclaim()
                        await self.drain()
                    except Outage as outage:
                        wait = self._outage_wait(outage)
                        log.error(
                            "%s. Not counting an attempt; pausing the queue, trying again in %.0f "
                            "seconds.",
                            outage,
                            wait,
                        )
                        await asyncio.sleep(wait)  # not cut short by NOTIFY
                        continue
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            self._wake.wait(), timeout=self.settings.poll_interval_seconds
                        )
            finally:
                heartbeat.cancel()
                self._remove_heartbeat()  # a stopped worker isn't healthy
        finally:
            with contextlib.suppress(Exception):
                await listen_conn.close(timeout=5)

"""The clip worker: queue semantics and the refresh -> download -> transcribe pipeline."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
import types
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from pathlib import Path

import asyncpg
import httpx
import pytest
from yks_clip_worker.config import WorkerSettings, asyncpg_dsn
from yks_clip_worker.discord_api import DiscordAPI, DiscordError, DiscordUnavailable
from yks_clip_worker.health import check, effective_max_age
from yks_clip_worker.media import link_expires_at, link_is_fresh, remove_stale_temp_dirs
from yks_clip_worker.queue import ClipQueue
from yks_clip_worker.transcriber import (
    ModelUnavailable,
    WhisperTranscriber,
    release_free_memory,
)
from yks_clip_worker.worker import Outage, Worker

CHANNEL = 111
MODEL = "small.en"  # the model the test worker runs
OLD_URL = "https://cdn.discordapp.com/attachments/111/{a}/clip.mp4?ex=old"
FRESH_URL = "https://cdn.discordapp.com/attachments/111/{a}/clip.mp4?ex=fresh"


async def insert_clip(
    pool: asyncpg.Pool, message_id: int, attachment_id: int, **extra: object
) -> int:
    columns = {
        "guild_id": 1,
        "channel_id": CHANNEL,
        "message_id": message_id,
        "attachment_id": attachment_id,
        "filename": "clip.mp4",
        "url": OLD_URL.format(a=attachment_id),
        **extra,
    }
    names = ", ".join(columns)
    params = ", ".join(f"${i}" for i in range(1, len(columns) + 1))
    return await pool.fetchval(
        f"INSERT INTO clips ({names}) VALUES ({params}) RETURNING id",
        *columns.values(),
    )


async def clip_row(pool: asyncpg.Pool, clip_id: int) -> asyncpg.Record:
    return await pool.fetchrow("SELECT * FROM clips WHERE id = $1", clip_id)


class FakeDiscord:
    """Serves the Discord API (messages) and the CDN (file bytes)."""

    def __init__(self) -> None:
        self.messages: dict[int, list[int]] = {}  # message id -> attachment ids
        self.cdn_status = 200
        self.cdn_body = b"\x00fake media bytes"
        self.rate_limit_once = False
        self.api_calls = 0
        self.live_links: set[str] = set()  # stored links the CDN still accepts
        self.me_status = 200  # GET /users/@me, the worker's "is Discord up?" probe
        self.message_status: dict[int, int] = {}  # message id -> forced HTTP status
        self.down = False  # the network is gone

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if self.down:
            raise httpx.ConnectError("network is down", request=request)
        if url == "https://discord.com/api/v10/users/@me":
            return httpx.Response(self.me_status, json={"id": "1"})
        if url.startswith("https://discord.com/api/v10/channels/"):
            self.api_calls += 1
            assert request.headers["Authorization"] == "Bot test-token"
            if self.rate_limit_once:
                self.rate_limit_once = False
                return httpx.Response(429, json={"retry_after": 0.01})
            message_id = int(url.rsplit("/", 1)[1])
            if message_id in self.message_status:
                return httpx.Response(self.message_status[message_id], text="nope")
            if message_id not in self.messages:
                return httpx.Response(404, json={"message": "Unknown Message"})
            attachments = [
                {"id": str(a), "url": FRESH_URL.format(a=a)} for a in self.messages[message_id]
            ]
            return httpx.Response(200, json={"id": str(message_id), "attachments": attachments})
        if "ex=fresh" in url or url in self.live_links:
            return httpx.Response(self.cdn_status, content=self.cdn_body)
        return httpx.Response(403)  # expired link


class Connector:
    """`connect` for Worker.run: opens LISTEN connections, remembering them."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.connections: list[asyncpg.Connection] = []

    async def __call__(self) -> asyncpg.Connection:
        conn = await asyncpg.connect(self.dsn)
        self.connections.append(conn)
        return conn


class FakeTranscriber:
    def __init__(self, text: str = "oh no they did another one") -> None:
        self.text = text
        self.paths: list[Path] = []
        self.error: Exception | None = None
        self.gate: asyncio.Event | None = None
        self.before: Callable[[], Awaitable[None]] | None = None  # runs while "transcribing"

    async def transcribe(self, path: Path) -> str:
        assert path.read_bytes() == b"\x00fake media bytes"  # noqa: ASYNC240 - tiny test file
        self.paths.append(path)
        if self.before is not None:
            await self.before()
        if self.gate is not None:  # block until the test lets it finish
            self.gate.set()
            await asyncio.sleep(60)
        if self.error:
            raise self.error
        return self.text


@pytest.fixture
def fake_discord() -> FakeDiscord:
    return FakeDiscord()


@pytest.fixture
def transcriber() -> FakeTranscriber:
    return FakeTranscriber()


@pytest.fixture
async def worker(
    pool: asyncpg.Pool, fake_discord: FakeDiscord, transcriber: FakeTranscriber, tmp_path: Path
) -> AsyncIterator[Worker]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake_discord.handler))
    settings = WorkerSettings(
        _env_file=None,
        auth_token="test-token",
        max_attempts=3,
        whisper_model=MODEL,
        heartbeat_file=str(tmp_path / "heartbeat"),
    )
    yield Worker(
        queue=ClipQueue(pool, model=MODEL),
        discord=DiscordAPI("test-token", http),
        http=http,
        transcriber=transcriber,
        settings=settings,
    )
    await http.aclose()


# --- queue --------------------------------------------------------------------------------


async def test_claim_order_and_filters(pool: asyncpg.Pool) -> None:
    queue = ClipQueue(pool, model=MODEL)
    oldest = await insert_clip(pool, 1, 1)
    await insert_clip(pool, 2, 2, deleted=True)
    await insert_clip(pool, 3, 3, status="done")
    later = await insert_clip(pool, 4, 4)
    await pool.execute("UPDATE clips SET retry_at = now() + interval '1 hour' WHERE id = $1", later)
    newest = await insert_clip(pool, 5, 5)

    first, second, third = await queue.claim(), await queue.claim(), await queue.claim()
    assert (first.id, second.id, third) == (newest, oldest, None)  # newest first
    assert first.attempts == 1
    assert (await clip_row(pool, first.id))["status"] == "processing"


async def test_concurrent_claims_never_share_a_clip(pool: asyncpg.Pool) -> None:
    for i in range(10):
        await insert_clip(pool, i, i)
    queue = ClipQueue(pool, model=MODEL)
    jobs = await asyncio.gather(*(queue.claim() for _ in range(12)))
    ids = [job.id for job in jobs if job]
    assert len(ids) == 10
    assert len(set(ids)) == 10


async def test_fail_backs_off_then_gives_up(pool: asyncpg.Pool) -> None:
    queue = ClipQueue(pool, model=MODEL)
    clip_id = await insert_clip(pool, 1, 1)
    for attempt in (1, 2):
        job = await queue.claim()
        assert job.attempts == attempt
        assert await queue.fail(job, "boom", max_attempts=3) == "pending"
        row = await clip_row(pool, clip_id)
        assert row["retry_at"] is not None
        await pool.execute("UPDATE clips SET retry_at = now() WHERE id = $1", clip_id)
    job = await queue.claim()
    assert await queue.fail(job, "boom", max_attempts=3) == "failed"
    row = await clip_row(pool, clip_id)
    assert (row["status"], row["last_error"], row["retry_at"]) == ("failed", "boom", None)


async def test_release_and_reclaim(pool: asyncpg.Pool) -> None:
    queue = ClipQueue(pool, model=MODEL)
    clip_id = await insert_clip(pool, 1, 1)
    await queue.release(await queue.claim())
    row = await clip_row(pool, clip_id)
    assert (row["status"], row["attempts"]) == ("pending", 0)

    await queue.claim()
    await pool.execute(
        "UPDATE clips SET claimed_at = now() - interval '2 hours' WHERE id = $1", clip_id
    )
    reclaimed = await queue.reclaim_stale(timedelta(minutes=30), max_attempts=3)
    assert (reclaimed.requeued, reclaimed.failed) == (1, 0)
    assert (await clip_row(pool, clip_id))["status"] == "pending"


# --- pipeline -------------------------------------------------------------------------------


async def test_transcribes_with_a_fresh_url(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord, transcriber: FakeTranscriber
) -> None:
    clip_id = await insert_clip(pool, 10, 20)
    fake_discord.messages[10] = [20]
    assert await worker.process_one() is True
    row = await clip_row(pool, clip_id)
    assert row["status"] == "done"
    assert row["transcription"] == "oh no they did another one"
    assert row["url"] == FRESH_URL.format(a=20)
    assert row["transcribed_at"] is not None
    assert (row["transcribed_model"], row["attempts"]) == (MODEL, 0)
    assert not transcriber.paths[0].exists()  # temp file cleaned up
    assert await worker.process_one() is False


def signed_url(attachment_id: int, expires: float) -> str:
    return f"https://cdn.discordapp.com/attachments/111/{attachment_id}/clip.mp4?ex={int(expires):x}&hm=abc"


async def test_unexpired_stored_link_skips_the_discord_api(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord
) -> None:
    url = signed_url(20, time.time() + 86400)
    fake_discord.live_links.add(url)
    clip_id = await insert_clip(pool, 10, 20, url=url)
    await worker.drain()
    row = await clip_row(pool, clip_id)
    assert (row["status"], row["url"]) == ("done", url)
    assert fake_discord.api_calls == 0


async def test_refused_stored_link_is_refreshed(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord
) -> None:
    url = signed_url(20, time.time() + 86400)  # looks valid, but the CDN says 403
    clip_id = await insert_clip(pool, 10, 20, url=url)
    fake_discord.messages[10] = [20]
    await worker.drain()
    row = await clip_row(pool, clip_id)
    assert (row["status"], row["url"]) == ("done", FRESH_URL.format(a=20))
    assert fake_discord.api_calls == 1


async def test_expired_stored_link_is_refreshed_first(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord
) -> None:
    url = signed_url(20, time.time() + 60)  # inside the safety margin
    fake_discord.live_links.add(url)
    clip_id = await insert_clip(pool, 10, 20, url=url)
    fake_discord.messages[10] = [20]
    await worker.drain()
    assert (await clip_row(pool, clip_id))["url"] == FRESH_URL.format(a=20)
    assert fake_discord.api_calls == 1


def test_link_expiry_parsing() -> None:
    assert link_expires_at(signed_url(1, 1_700_000_000)) == 1_700_000_000
    assert link_expires_at(OLD_URL.format(a=1)) is None  # not hex
    assert link_expires_at("https://cdn.discordapp.com/attachments/1/2/a.mp4") is None
    assert link_is_fresh(signed_url(1, 2000), now=1000)
    assert not link_is_fresh(signed_url(1, 1500), now=1000)  # within the 10 minute margin
    assert not link_is_fresh(OLD_URL.format(a=1), now=1000)


async def test_full_text_search_sees_the_transcript(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord
) -> None:
    clip_id = await insert_clip(pool, 10, 20)
    fake_discord.messages[10] = [20]
    await worker.drain()
    hit = await pool.fetchval(
        "SELECT id FROM clips WHERE search @@ websearch_to_tsquery('english', 'another')"
    )
    assert hit == clip_id


async def test_empty_transcript_is_done(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord, transcriber: FakeTranscriber
) -> None:
    transcriber.text = ""
    clip_id = await insert_clip(pool, 10, 20)
    fake_discord.messages[10] = [20]
    await worker.drain()
    row = await clip_row(pool, clip_id)
    assert (row["status"], row["transcription"]) == ("done", "")


@pytest.mark.parametrize("attachments", [None, [99]])  # message gone / attachment removed
async def test_deleted_messages_are_skipped(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord, attachments: list[int] | None
) -> None:
    clip_id = await insert_clip(pool, 10, 20)
    if attachments is not None:
        fake_discord.messages[10] = attachments
    await worker.drain()
    row = await clip_row(pool, clip_id)
    assert (row["status"], row["deleted"]) == ("skipped", True)


async def test_download_errors_retry_later(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord
) -> None:
    clip_id = await insert_clip(pool, 10, 20)
    fake_discord.messages[10] = [20]
    fake_discord.cdn_status = 503
    await worker.drain()  # one attempt, then it waits for retry_at
    row = await clip_row(pool, clip_id)
    assert (row["status"], row["attempts"]) == ("pending", 1)
    assert "503" in row["last_error"]


async def test_too_big_fails_permanently(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord
) -> None:
    worker.settings = worker.settings.model_copy(update={"max_download_mb": 0})
    clip_id = await insert_clip(pool, 10, 20)
    fake_discord.messages[10] = [20]
    await worker.drain()
    row = await clip_row(pool, clip_id)
    assert row["status"] == "failed"
    assert "MAX_DOWNLOAD_MB" in row["last_error"]


async def test_transcriber_errors_are_recorded(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord, transcriber: FakeTranscriber
) -> None:
    transcriber.error = RuntimeError("decoder exploded")
    clip_id = await insert_clip(pool, 10, 20)
    fake_discord.messages[10] = [20]
    await worker.drain()
    row = await clip_row(pool, clip_id)
    assert row["status"] == "pending"
    assert row["last_error"] == "RuntimeError: decoder exploded"


async def test_rate_limits_are_waited_out(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord
) -> None:
    fake_discord.rate_limit_once = True
    clip_id = await insert_clip(pool, 10, 20)
    fake_discord.messages[10] = [20]
    await worker.drain()
    assert (await clip_row(pool, clip_id))["status"] == "done"
    assert fake_discord.api_calls == 2


async def test_cancel_mid_job_hands_the_clip_back(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord, transcriber: FakeTranscriber
) -> None:
    clip_id = await insert_clip(pool, 10, 20)
    fake_discord.messages[10] = [20]
    transcriber.gate = asyncio.Event()  # transcribe() sets it, then hangs
    task = asyncio.create_task(worker.process_one())
    await asyncio.wait_for(transcriber.gate.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    row = await clip_row(pool, clip_id)
    assert (row["status"], row["attempts"]) == ("pending", 0)


async def test_run_wakes_on_notify(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord, worker_dsn: str
) -> None:
    worker.settings = worker.settings.model_copy(update={"poll_interval_seconds": 120})
    connect = Connector(worker_dsn)
    task = asyncio.create_task(worker.run(connect))
    try:
        await asyncio.sleep(0.2)  # let it drain the (empty) queue and start waiting
        fake_discord.messages[10] = [20]
        clip_id = await insert_clip(pool, 10, 20)  # the trigger sends NOTIFY clips_new
        for _ in range(100):
            if (await clip_row(pool, clip_id))["status"] == "done":
                break
            await asyncio.sleep(0.05)
        assert (await clip_row(pool, clip_id))["status"] == "done"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


# --- re-transcribing clips made with another model ----------------------------------------------


async def insert_done(
    pool: asyncpg.Pool, message_id: int, model: str | None, **extra: object
) -> int:
    return await insert_clip(
        pool,
        message_id,
        message_id,
        status="done",
        transcription="old words",
        transcribed_model=model,
        **extra,
    )


async def test_redo_replaces_an_old_models_transcript(
    worker: Worker,
    pool: asyncpg.Pool,
    fake_discord: FakeDiscord,
    transcriber: FakeTranscriber,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clip_id = await insert_done(pool, 10, "tiny.en")
    fake_discord.messages[10] = [10]
    transcriber.gate = asyncio.Event()  # hold it mid-transcription to look at the row
    task = asyncio.create_task(worker.process_one())
    await asyncio.wait_for(transcriber.gate.wait(), 5)
    row = await clip_row(pool, clip_id)
    # Still searchable by its old transcript while it's being redone.
    assert (row["status"], row["transcription"], row["attempts"]) == ("done", "old words", 1)
    assert row["claimed_at"] is not None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    row = await clip_row(pool, clip_id)  # handed back untouched
    assert (row["status"], row["claimed_at"], row["attempts"]) == ("done", None, 0)

    transcriber.gate = None
    with caplog.at_level(logging.INFO, logger="yks_clip_worker.worker"):
        assert await worker.process_one() is True
    assert (
        f"Clip {clip_id} re-transcribed (tiny.en -> {MODEL})\n"
        "  before: old words\n"
        "  after:  oh no they did another one"
    ) in caplog.messages
    row = await clip_row(pool, clip_id)
    assert (row["status"], row["transcription"]) == ("done", "oh no they did another one")
    assert (row["transcribed_model"], row["attempts"], row["claimed_at"]) == (MODEL, 0, None)
    assert await worker.process_one() is False  # nothing left to redo


async def test_redo_only_unknown_or_other_models(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord
) -> None:
    await insert_done(pool, 1, None)  # unknown: left alone
    await insert_done(pool, 2, MODEL)  # already current
    await insert_done(pool, 3, "tiny.en", deleted=True)
    await insert_clip(pool, 4, 4, status="failed", transcribed_model="tiny.en")
    assert await worker.queue.redo_backlog(max_attempts=3) == 0
    assert await worker.process_one() is False

    old = await insert_done(pool, 5, "tiny.en")
    assert await worker.queue.redo_backlog(max_attempts=3) == 1
    worker.settings = worker.settings.model_copy(update={"retranscribe": False})
    assert await worker.process_one() is False
    assert (await clip_row(pool, old))["claimed_at"] is None


async def test_new_clips_go_before_redos(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord, transcriber: FakeTranscriber
) -> None:
    old = await insert_done(pool, 1, "tiny.en")
    new = await insert_clip(pool, 2, 2)
    fake_discord.messages.update({1: [1], 2: [2]})
    assert await worker.process_one() is True
    assert (await clip_row(pool, new))["status"] == "done"
    assert (await clip_row(pool, old))["transcribed_model"] == "tiny.en"
    assert await worker.process_one() is True
    assert (await clip_row(pool, old))["transcribed_model"] == MODEL


async def test_failed_redo_keeps_the_old_transcript(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord, transcriber: FakeTranscriber
) -> None:
    transcriber.error = RuntimeError("decoder exploded")
    clip_id = await insert_done(pool, 10, "tiny.en")
    fake_discord.messages[10] = [10]
    for attempt in (1, 2, 3):
        await pool.execute("UPDATE clips SET retry_at = NULL WHERE id = $1", clip_id)
        assert await worker.process_one() is True
        row = await clip_row(pool, clip_id)
        assert (row["status"], row["transcription"], row["attempts"]) == (
            "done",
            "old words",
            attempt,
        )
        assert row["last_error"] == "RuntimeError: decoder exploded"
        assert (row["retry_at"] is None) == (attempt == 3)  # backoff, until it gives up
    assert await worker.process_one() is False  # given up: not claimed again
    assert row["transcribed_model"] == "tiny.en"


async def test_permanent_redo_failure_gives_up_at_once(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord
) -> None:
    worker.settings = worker.settings.model_copy(update={"max_download_mb": 0})
    clip_id = await insert_done(pool, 10, "tiny.en")
    fake_discord.messages[10] = [10]
    assert await worker.process_one() is True
    row = await clip_row(pool, clip_id)
    assert (row["status"], row["transcription"], row["attempts"]) == ("done", "old words", 3)
    assert "MAX_DOWNLOAD_MB" in row["last_error"]
    assert await worker.process_one() is False


async def test_redo_of_a_deleted_message_drops_the_clip(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord
) -> None:
    clip_id = await insert_done(pool, 10, "tiny.en")  # the message isn't in fake_discord
    assert await worker.process_one() is True
    row = await clip_row(pool, clip_id)
    assert (row["status"], row["deleted"]) == ("skipped", True)


async def test_stale_redo_claims_are_taken_again(pool: asyncpg.Pool) -> None:
    queue = ClipQueue(pool, model=MODEL)
    clip_id = await insert_done(pool, 10, "tiny.en")
    stale = timedelta(minutes=30)
    assert (await queue.claim_redo(max_attempts=3, stale_after=stale)).id == clip_id
    assert await queue.claim_redo(max_attempts=3, stale_after=stale) is None  # taken
    await pool.execute(
        "UPDATE clips SET claimed_at = now() - interval '2 hours' WHERE id = $1", clip_id
    )
    job = await queue.claim_redo(max_attempts=3, stale_after=stale)
    assert (job.id, job.attempts, job.redo) == (clip_id, 2, True)


# --- health -------------------------------------------------------------------------------------


def heartbeat_exists(worker: Worker) -> bool:
    return Path(worker.settings.heartbeat_file).exists()


async def test_heartbeat_when_healthy(worker: Worker) -> None:
    heartbeat = Path(worker.settings.heartbeat_file)
    assert await worker.beat() is True
    assert check(heartbeat, 120) is None


async def test_no_heartbeat_when_stuck(worker: Worker) -> None:
    limit = worker.settings.transcribe_timeout_seconds + worker.settings.stall_margin_seconds
    assert not worker.stalled()  # idle: however long the poll interval is
    worker._busy_since = time.monotonic() - limit - 1  # one clip has taken this long
    assert worker.stalled()
    assert await worker.beat() is False
    assert not heartbeat_exists(worker)

    worker.settings = worker.settings.model_copy(update={"transcribe_timeout_seconds": 0})
    assert not worker.stalled()  # without a timeout, no way to tell


async def test_no_heartbeat_without_the_database(
    worker: Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused() -> None:
        raise ConnectionRefusedError("database is down")

    monkeypatch.setattr(worker.queue, "ping", refused)
    assert await worker.beat() is False
    assert not heartbeat_exists(worker)


async def test_run_keeps_the_heartbeat_and_removes_it_on_exit(
    worker: Worker, worker_dsn: str
) -> None:
    connect = Connector(worker_dsn)
    task = asyncio.create_task(worker.run(connect))
    try:
        for _ in range(100):
            if heartbeat_exists(worker):
                break
            await asyncio.sleep(0.05)
        assert heartbeat_exists(worker)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not heartbeat_exists(worker)


def test_health_check(tmp_path: Path) -> None:
    heartbeat = tmp_path / "heartbeat"
    assert "no heartbeat file" in check(heartbeat, 120)
    heartbeat.touch()
    modified = heartbeat.stat().st_mtime
    assert check(heartbeat, 120, now=modified + 60) is None
    assert "last heartbeat 180s ago" in check(heartbeat, 120, now=modified + 180)


# --- config and the Whisper wrapper -----------------------------------------------------------


def test_dsn_accepts_the_bots_url() -> None:
    assert asyncpg_dsn("postgresql+asyncpg://u:p@db/yks") == "postgresql://u:p@db/yks"
    assert asyncpg_dsn("postgres://u:p@db/yks") == "postgresql://u:p@db/yks"


def test_whisper_transcriber_joins_segments(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: dict[str, object] = {}

    class FakeModel:
        def __init__(self, name: str, *, device: str, compute_type: str, cpu_threads: int) -> None:
            calls["init"] = (name, device, compute_type, cpu_threads)

        def transcribe(self, path: str, **kwargs: object):
            calls["kwargs"] = kwargs
            segments = (
                types.SimpleNamespace(text=t) for t in (" Oh no, ", "they did ", " another.")
            )
            return segments, None

    monkeypatch.setitem(
        sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=FakeModel)
    )
    monkeypatch.setattr("yks_clip_worker.transcriber.has_audio", lambda path: True)
    trims: list[int] = []
    monkeypatch.setattr("yks_clip_worker.transcriber.release_free_memory", lambda: trims.append(1))
    transcriber = WhisperTranscriber("tiny.en", compute_type="int8", cpu_threads=2)
    assert transcriber.transcribe(tmp_path / "x.mp4") == "Oh no, they did another."
    assert calls["init"] == ("tiny.en", "cpu", "int8", 2)
    assert calls["kwargs"]["language"] == "en"
    assert calls["kwargs"]["vad_filter"] is True
    assert len(trims) == 2  # after loading the model, and after the clip
    transcriber.transcribe(tmp_path / "y.mp4")  # model is loaded once
    assert len(trims) == 3


def test_whisper_transcriber_loads_from_model_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    loaded: list[str] = []

    class FakeModel:
        def __init__(self, name: str, **kwargs: object) -> None:
            loaded.append(name)

        def transcribe(self, path: str, **kwargs: object):
            assert kwargs["language"] == "en"  # still from the model's name, not the path
            return iter(()), None

    monkeypatch.setitem(
        sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=FakeModel)
    )
    monkeypatch.setattr("yks_clip_worker.transcriber.has_audio", lambda path: True)
    transcriber = WhisperTranscriber("medium.en", model_path="/models/converted/medium.en-int8")
    assert transcriber.transcribe(tmp_path / "x.mp4") == ""
    assert loaded == ["/models/converted/medium.en-int8"]


@pytest.mark.parametrize(
    ("model", "language", "expected"),
    [
        ("medium.en", "", "en"),
        ("distil-large-v3", "", None),
        ("distil-large-v3", "en", "en"),
        ("large-v3", "fr", "fr"),
    ],
)
def test_whisper_transcriber_language(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    model: str,
    language: str,
    expected: str | None,
) -> None:
    seen: dict[str, object] = {}

    class FakeModel:
        def __init__(self, name: str, **kwargs: object) -> None:
            pass

        def transcribe(self, path: str, **kwargs: object):
            seen.update(kwargs)
            return iter(()), None

    monkeypatch.setitem(
        sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=FakeModel)
    )
    monkeypatch.setattr("yks_clip_worker.transcriber.has_audio", lambda path: True)
    WhisperTranscriber(model, language=language).transcribe(tmp_path / "x.mp4")
    assert seen["language"] == expected


def test_release_free_memory_is_safe_to_call() -> None:
    release_free_memory()  # glibc: trims the heap; elsewhere: does nothing


def test_health_limit_is_at_least_two_beats() -> None:
    assert effective_max_age(120, 30) == 120
    assert effective_max_age(120, 60) == 130  # the short worker's interval, same .env


# --- outages: Discord or the model is down, so no clip should lose an attempt -------------------


def discord_down(fake: FakeDiscord) -> None:
    fake.message_status.update({m: 500 for m in range(1, 20)})
    fake.me_status = 500


def discord_up(fake: FakeDiscord) -> None:
    fake.message_status.clear()
    fake.me_status = 200
    fake.down = False


async def test_an_outage_leaves_the_backlog_untouched_and_recovers(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord
) -> None:
    ids = []
    for message in (1, 2, 3):
        fake_discord.messages[message] = [message]
        ids.append(await insert_clip(pool, message, message))
    discord_down(fake_discord)
    with pytest.raises(Outage):
        await worker.drain()
    for clip_id in ids:
        row = await clip_row(pool, clip_id)
        assert (row["status"], row["attempts"], row["claimed_at"]) == ("pending", 0, None)
        assert row["retry_at"] is None

    discord_up(fake_discord)
    assert await worker.drain() == 3
    assert {(await clip_row(pool, i))["status"] for i in ids} == {"done"}


@pytest.mark.parametrize("failure", ["401", "network"])
async def test_a_bad_token_or_no_network_is_an_outage(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord, failure: str
) -> None:
    fake_discord.messages[1] = [1]
    clip_id = await insert_clip(pool, 1, 1)
    if failure == "401":
        fake_discord.message_status[1] = 401
        fake_discord.me_status = 401
    else:
        fake_discord.down = True
    with pytest.raises(Outage):
        await worker.process_one()
    assert (await clip_row(pool, clip_id))["attempts"] == 0


async def test_a_clip_that_alone_gets_a_5xx_counts_an_attempt(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord
) -> None:
    fake_discord.message_status[1] = 500  # but /users/@me is fine
    clip_id = await insert_clip(pool, 1, 1)
    assert await worker.process_one() is True
    row = await clip_row(pool, clip_id)
    assert (row["status"], row["attempts"]) == ("pending", 1)
    assert "500" in row["last_error"]
    assert row["retry_at"] is not None


async def test_a_download_5xx_is_an_outage_only_if_discord_is_down_too(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord
) -> None:
    fake_discord.messages[1] = [1]
    fake_discord.cdn_status = 503
    clip_id = await insert_clip(pool, 1, 1)
    fake_discord.me_status = 503
    with pytest.raises(Outage):
        await worker.process_one()
    assert (await clip_row(pool, clip_id))["attempts"] == 0
    fake_discord.me_status = 200
    assert await worker.process_one() is True
    assert (await clip_row(pool, clip_id))["attempts"] == 1


async def test_a_long_rate_limit_is_an_outage_with_its_wait(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord
) -> None:
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(429, json={"retry_after": 600}))
    )
    with pytest.raises(DiscordUnavailable) as caught:
        await DiscordAPI("t", http).fetch_message(1, 2)
    assert caught.value.retry_after == 600
    assert worker._outage_wait(Outage("x", retry_after=1200)) == 1200


async def test_discord_api_error_classes() -> None:
    def api(handler: Callable[[httpx.Request], httpx.Response]) -> DiscordAPI:
        return DiscordAPI("t", httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    with pytest.raises(DiscordUnavailable):
        await api(lambda r: httpx.Response(503)).fetch_message(1, 2)
    with pytest.raises(DiscordUnavailable):
        await api(lambda r: httpx.Response(401)).fetch_message(1, 2)
    with pytest.raises(DiscordError) as caught:  # this clip's own problem
        await api(lambda r: httpx.Response(403)).fetch_message(1, 2)
    assert not isinstance(caught.value, DiscordUnavailable)

    # A 429 that isn't JSON falls back to Retry-After, else 1s; repeated ones give up.
    calls = []

    def limited(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) < 3:
            return httpx.Response(
                429, text="<html>cloudflare</html>", headers={"Retry-After": "0.01"}
            )
        return httpx.Response(200, json={"id": "2"})

    assert await api(limited).fetch_message(1, 2) == {"id": "2"}
    with pytest.raises(DiscordUnavailable, match="repeatedly"):
        await api(
            lambda r: httpx.Response(429, text="x", headers={"Retry-After": "0"})
        ).fetch_message(1, 2)

    def network(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    with pytest.raises(DiscordUnavailable):
        await api(network).fetch_message(1, 2)
    with pytest.raises(DiscordUnavailable):
        await api(network).check()
    with pytest.raises(DiscordUnavailable):
        await api(lambda r: httpx.Response(401)).check()
    await api(lambda r: httpx.Response(200, json={})).check()


async def test_a_model_that_wont_load_is_an_outage(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord, transcriber: FakeTranscriber
) -> None:
    transcriber.error = ModelUnavailable("Couldn't load the Whisper model: out of memory")
    fake_discord.messages[1] = [1]
    clip_id = await insert_clip(pool, 1, 1)
    with pytest.raises(Outage, match="out of memory"):
        await worker.process_one()
    row = await clip_row(pool, clip_id)
    assert (row["status"], row["attempts"], row["last_error"]) == ("pending", 0, None)
    transcriber.error = None
    assert await worker.process_one() is True
    assert (await clip_row(pool, clip_id))["status"] == "done"


async def wait_for_row(
    pool: asyncpg.Pool, clip_id: int, status: str, within: float = 5.0
) -> asyncpg.Record:
    deadline = time.monotonic() + within
    while (row := await clip_row(pool, clip_id))["status"] != status:
        assert time.monotonic() < deadline, f"clip {clip_id} is {row['status']}, not {status}"
        await asyncio.sleep(0.02)
    return row


async def test_run_waits_out_an_outage_then_carries_on(
    worker: Worker,
    pool: asyncpg.Pool,
    fake_discord: FakeDiscord,
    worker_dsn: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    worker.outage_delays = (0.6,)
    fake_discord.messages.update({1: [1], 2: [2]})
    first = await insert_clip(pool, 1, 1)
    discord_down(fake_discord)
    caplog.set_level(logging.INFO)
    task = asyncio.create_task(worker.run(Connector(worker_dsn)))
    try:
        for _ in range(100):
            if any(r.levelno == logging.ERROR for r in caplog.records):
                break
            await asyncio.sleep(0.02)
        error = next(r.getMessage() for r in caplog.records if r.levelno == logging.ERROR)
        assert "HTTP 500" in error and "trying again in 1 seconds" in error
        assert (await clip_row(pool, first))["attempts"] == 0
        assert heartbeat_exists(worker) or await worker.beat()  # still healthy while waiting

        # Discord is back and a NOTIFY arrives, but the wait isn't cut short.
        discord_up(fake_discord)
        second = await insert_clip(pool, 2, 2)
        await asyncio.sleep(0.2)
        assert (await clip_row(pool, second))["status"] == "pending"
        await wait_for_row(pool, first, "done")
        await wait_for_row(pool, second, "done")
        assert worker._outages == 0  # handled normally: the delay starts over
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_outage_delays_grow_and_cap(worker: Worker) -> None:
    waits = [worker._outage_wait(Outage("x")) for _ in range(7)]
    assert waits == [60, 120, 240, 480, 900, 900, 900]


async def test_cancel_during_an_outage_wait_is_immediate(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord, worker_dsn: str
) -> None:
    fake_discord.messages[1] = [1]
    clip_id = await insert_clip(pool, 1, 1)
    discord_down(fake_discord)
    connect = Connector(worker_dsn)
    task = asyncio.create_task(worker.run(connect))  # default delays: 1 minute
    await asyncio.sleep(0.5)  # it's waiting now
    assert not task.done()
    started = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < 2
    assert connect.connections[0].is_closed()
    assert not heartbeat_exists(worker)
    assert (await clip_row(pool, clip_id))["attempts"] == 0


# --- reclaiming, leases and ordering ------------------------------------------------------------


async def test_reclaim_fails_a_clip_that_keeps_killing_the_worker(pool: asyncpg.Pool) -> None:
    queue = ClipQueue(pool, model=MODEL)
    doomed = await insert_clip(pool, 1, 1, status="processing", attempts=3)
    retried = await insert_clip(pool, 2, 2, status="processing", attempts=1)
    await pool.execute("UPDATE clips SET claimed_at = now() - interval '2 hours'")
    reclaimed = await queue.reclaim_stale(timedelta(minutes=30), max_attempts=3)
    assert (reclaimed.requeued, reclaimed.failed) == (1, 1)
    row = await clip_row(pool, doomed)
    assert (row["status"], row["claimed_at"]) == ("failed", None)
    assert "worker died" in row["last_error"]
    assert (await clip_row(pool, retried))["status"] == "pending"


async def test_drain_reclaims_while_a_long_backlog_runs(
    worker: Worker, pool: asyncpg.Pool, fake_discord: FakeDiscord, transcriber: FakeTranscriber
) -> None:
    worker.reclaim_interval = 0.0
    fake_discord.messages.update({1: [1], 2: [2]})
    await insert_clip(pool, 1, 1)
    orphan = 0

    async def a_worker_dies_meanwhile() -> None:
        nonlocal orphan
        transcriber.before = None
        orphan = await insert_clip(pool, 2, 2, status="processing", attempts=1)
        await pool.execute(
            "UPDATE clips SET claimed_at = now() - interval '2 hours' WHERE id = $1", orphan
        )

    transcriber.before = a_worker_dies_meanwhile
    assert await worker.drain() == 2  # the orphan was put back during the drain and done
    assert (await clip_row(pool, orphan))["status"] == "done"


async def test_a_lost_claim_cannot_overwrite_the_new_owners_result(
    worker: Worker, pool: asyncpg.Pool, caplog: pytest.LogCaptureFixture
) -> None:
    queue = worker.queue
    clip_id = await insert_clip(pool, 1, 1)
    old = await queue.claim()  # worker A, attempt 1
    await pool.execute("UPDATE clips SET claimed_at = now() - interval '2 hours'")
    await queue.reclaim_stale(timedelta(minutes=30), max_attempts=3)
    new = await queue.claim()  # worker B, attempt 2
    assert (old.id, old.attempts, new.attempts) == (clip_id, 1, 2)

    assert not await queue.complete(old, "A's late result")
    assert await queue.fail(old, "A's late error", max_attempts=3) is None
    assert not await queue.release(old)
    assert not await queue.mark_deleted(old)
    assert not await queue.update_url(old, "https://elsewhere")
    assert not await queue.renew(old)
    row = await clip_row(pool, clip_id)
    assert (row["status"], row["transcription"], row["attempts"]) == ("processing", None, 2)
    assert row["claimed_at"] is not None and row["url"] == OLD_URL.format(a=1)

    assert await queue.complete(new, "B's result")
    assert (await clip_row(pool, clip_id))["transcription"] == "B's result"
    assert not await queue.complete(new, "twice")  # claim over once it's done


async def test_the_worker_does_not_report_success_for_a_lost_claim(
    worker: Worker,
    pool: asyncpg.Pool,
    fake_discord: FakeDiscord,
    transcriber: FakeTranscriber,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_discord.messages[1] = [1]
    clip_id = await insert_clip(pool, 1, 1)

    async def taken_by_another_worker() -> None:
        await pool.execute("UPDATE clips SET attempts = 2 WHERE id = $1", clip_id)

    transcriber.before = taken_by_another_worker
    with caplog.at_level(logging.INFO, logger="yks_clip_worker.worker"):
        assert await worker.process_one() is True
    assert "no longer ours" in caplog.text
    assert f"Clip {clip_id} done" not in caplog.text
    assert (await clip_row(pool, clip_id))["status"] == "processing"  # not ours to touch


async def test_the_claim_is_renewed_while_a_clip_is_worked_on(
    worker: Worker,
    pool: asyncpg.Pool,
    fake_discord: FakeDiscord,
    transcriber: FakeTranscriber,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker.lease_renew_seconds = 0.05
    fake_discord.messages[1] = [1]
    clip_id = await insert_clip(pool, 1, 1)
    await pool.execute("UPDATE clips SET claimed_at = now() - interval '1 hour'")  # taken long ago
    renewals = 0
    real_renew = worker.queue.renew

    async def flaky_renew(job):
        nonlocal renewals
        renewals += 1
        if renewals == 1:
            raise OSError("database hiccup")  # the renewal task must survive this
        return await real_renew(job)

    monkeypatch.setattr(worker.queue, "renew", flaky_renew)
    before = (await clip_row(pool, clip_id))["claimed_at"]

    async def a_long_clip() -> None:
        await asyncio.sleep(0.4)

    # The claim restarts the clock: look at claimed_at while the clip is in progress.
    transcriber.before = a_long_clip
    assert await worker.process_one() is True
    assert renewals >= 3  # kept going after the failure
    assert (await clip_row(pool, clip_id))["status"] == "done"
    stopped_at = renewals
    await asyncio.sleep(0.2)
    assert renewals == stopped_at  # the renewal task is gone
    assert before is not None


async def test_renewal_moves_claimed_at_forward(worker: Worker, pool: asyncpg.Pool) -> None:
    clip_id = await insert_clip(pool, 1, 1)
    job = await worker.queue.claim()
    await pool.execute(
        "UPDATE clips SET claimed_at = now() - interval '1 hour' WHERE id = $1", clip_id
    )
    assert await worker.queue.renew(job)
    age = await pool.fetchval("SELECT now() - claimed_at FROM clips WHERE id = $1", clip_id)
    assert age < timedelta(seconds=5)


async def test_newest_message_goes_first_even_if_a_backfill_inserted_it_first(
    pool: asyncpg.Pool,
) -> None:
    queue = ClipQueue(pool, model=MODEL)
    newest = await insert_clip(pool, 900, 1)  # a backfill inserts newest first...
    middle = await insert_clip(pool, 500, 2)
    oldest = await insert_clip(pool, 100, 3)  # ...so the oldest message has the highest id
    assert [(await queue.claim()).id for _ in range(3)] == [newest, middle, oldest]

    await pool.execute(
        "UPDATE clips SET status = 'done', transcribed_model = 'tiny.en', claimed_at = NULL"
    )
    redo = await queue.claim_redo(max_attempts=3, stale_after=timedelta(minutes=30))
    assert redo.id == newest


# --- the LISTEN connection ----------------------------------------------------------------------


async def test_run_reconnects_after_postgres_drops_the_listen_connection(
    worker: Worker,
    pool: asyncpg.Pool,
    fake_discord: FakeDiscord,
    worker_dsn: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    worker.settings = worker.settings.model_copy(update={"poll_interval_seconds": 120})
    connect = Connector(worker_dsn)
    task = asyncio.create_task(worker.run(connect))
    try:
        await asyncio.sleep(0.3)
        first = connect.connections[0]
        # Only the listener's own backend: the server is shared with other databases and people.
        pid = first.get_server_pid()
        assert await pool.fetchval("SELECT pg_terminate_backend($1)", pid)
        for _ in range(100):
            if len(connect.connections) == 2:
                break
            await asyncio.sleep(0.05)
        assert len(connect.connections) == 2
        assert first.is_closed()
        assert "LISTEN connection was lost" in caplog.text

        fake_discord.messages[10] = [20]
        clip_id = await insert_clip(pool, 10, 20)  # NOTIFY arrives on the new connection
        await wait_for_row(pool, clip_id, "done")
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert connect.connections[1].is_closed()  # closed at shutdown


async def test_a_failed_reconnect_ends_the_worker(worker: Worker, worker_dsn: str) -> None:
    real = Connector(worker_dsn)

    async def connect() -> asyncpg.Connection:
        if real.connections:
            raise ConnectionRefusedError("postgres is down")
        return await real()

    worker.settings = worker.settings.model_copy(update={"poll_interval_seconds": 120})
    task = asyncio.create_task(worker.run(connect))
    await asyncio.sleep(0.3)
    real.connections[0].terminate()
    with pytest.raises(ConnectionRefusedError):
        await asyncio.wait_for(task, 5)


# --- start-up housekeeping ----------------------------------------------------------------------


def test_stale_temp_dirs_are_removed(tmp_path: Path) -> None:
    import os

    old, fresh, other = tmp_path / "yks-clip-old", tmp_path / "yks-clip-new", tmp_path / "keep"
    for directory in (old, fresh, other):
        directory.mkdir()
        (directory / "clip.mp4").write_bytes(b"x")
    long_ago = time.time() - 3 * 3600
    os.utime(old, (long_ago, long_ago))
    os.utime(other, (long_ago, long_ago))
    assert remove_stale_temp_dirs(root=tmp_path) == 1
    assert not old.exists() and fresh.exists() and other.exists()
    assert remove_stale_temp_dirs(root=tmp_path / "missing") == 0  # errors are ignored


def test_whisper_transcriber_loads_on_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    loads: list[str] = []

    class FakeModel:
        def __init__(self, name: str, **kwargs: object) -> None:
            loads.append(name)

    monkeypatch.setitem(
        sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=FakeModel)
    )
    transcriber = WhisperTranscriber("tiny.en")
    transcriber.load()
    transcriber.load()
    assert loads == ["tiny.en"]  # once, before any clip

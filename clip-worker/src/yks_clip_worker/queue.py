"""The transcription queue: the `clips` table, used through plain SQL.

Contract with the bot (schema owned by the bot's Alembic migrations):
* The bot inserts rows with `status = 'pending'`; a trigger sends `NOTIFY clips_new, '<id>'`.
* The worker moves a row `pending -> processing -> done | failed`, or marks it `deleted` +
  `skipped` if the Discord message is gone.
* When nothing is pending, the worker re-transcribes `done` clips whose `transcribed_model` isn't
  its own model. Those stay `done` (and searchable, with the old transcript) throughout: the claim
  only sets `claimed_at`. A redo that fails for good keeps the old transcript, with `last_error`
  set and `attempts` at the limit, and isn't tried again.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

import asyncpg

NOTIFY_CHANNEL = "clips_new"


@dataclass(frozen=True)
class Job:
    id: int
    channel_id: int
    message_id: int
    attachment_id: int
    url: str
    filename: str
    attempts: int  # including this one
    redo: bool = False  # re-transcribing a `done` clip made with another model
    # A redo's transcript and model before this run, to log next to the new ones.
    old_transcription: str | None = None
    old_model: str | None = None


@dataclass(frozen=True)
class Reclaimed:
    requeued: int  # back to `pending`
    failed: int  # out of attempts: marked `failed`


# The claim a worker holds on a job, as an SQL condition: $1 id, $2 attempts, $3 status.
LEASE = "id = $1 AND attempts = $2 AND claimed_at IS NOT NULL AND status = $3::varchar"


def _status(job: Job) -> str:
    """The status a claimed job's row has: a redo stays `done` while it's being redone."""
    return "done" if job.redo else "processing"


def _applied(result: str) -> bool:
    """Did an UPDATE ("UPDATE <n>") change a row?"""
    return int(result.split()[-1]) > 0


def backoff(attempts: int) -> timedelta:
    """Wait 1, 4, 9, ... minutes after the 1st, 2nd, 3rd failure."""
    return timedelta(minutes=attempts * attempts)


class ClipQueue:
    def __init__(self, pool: asyncpg.Pool, *, model: str) -> None:
        self.pool = pool
        self.model = model  # the Whisper model this worker runs, recorded with each transcript

    async def reclaim_stale(self, older_than: timedelta, *, max_attempts: int) -> Reclaimed:
        """Put back clips left in `processing` (worker crashed or was killed mid-job).

        A clip that has used all its attempts is marked `failed` instead: it probably kills the
        worker (out of memory, say), and would otherwise be retried for ever."""
        rows = await self.pool.fetch(
            """
            UPDATE clips SET
                status = CASE WHEN attempts >= $2 THEN 'failed' ELSE 'pending' END,
                claimed_at = NULL,
                last_error = CASE WHEN attempts >= $2
                    THEN 'The worker died while transcribing this clip' ELSE last_error END
            WHERE status = 'processing' AND claimed_at < now() - $1::interval
            RETURNING status
            """,
            older_than,
            max_attempts,
        )
        failed = sum(row["status"] == "failed" for row in rows)
        return Reclaimed(requeued=len(rows) - failed, failed=failed)

    async def claim(self) -> Job | None:
        """Take the newest ready clip, so fresh posts are searchable quickly even during a
        big backfill. SKIP LOCKED lets several workers run side by side.

        "Newest" is the Discord message, not the row: a history backfill inserts newest first, so
        the oldest messages have the highest ids."""
        row = await self.pool.fetchrow(
            """
            UPDATE clips
            SET status = 'processing', claimed_at = now(), attempts = attempts + 1
            WHERE id = (
                SELECT id FROM clips
                WHERE status = 'pending' AND NOT deleted
                  AND (retry_at IS NULL OR retry_at <= now())
                ORDER BY message_id DESC, id DESC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            RETURNING id, channel_id, message_id, attachment_id, url, filename, attempts
            """
        )
        return Job(**dict(row)) if row else None

    async def claim_redo(self, *, max_attempts: int, stale_after: timedelta) -> Job | None:
        """Take the newest `done` clip transcribed by another model, to transcribe it again.

        It stays `done`, so /findtheclimp keeps finding it by its old transcript meanwhile.
        `claimed_at` marks it as taken; a claim older than `stale_after` (the worker was killed)
        can be taken again. Clips with an unknown model (NULL) are left alone.
        """
        row = await self.pool.fetchrow(
            """
            UPDATE clips SET claimed_at = now(), attempts = attempts + 1
            WHERE id = (
                SELECT id FROM clips
                WHERE status = 'done' AND NOT deleted
                  AND transcribed_model IS NOT NULL AND transcribed_model <> $1
                  AND attempts < $2
                  AND (retry_at IS NULL OR retry_at <= now())
                  AND (claimed_at IS NULL OR claimed_at < now() - $3::interval)
                ORDER BY message_id DESC, id DESC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            RETURNING id, channel_id, message_id, attachment_id, url, filename, attempts,
                transcription AS old_transcription, transcribed_model AS old_model
            """,
            self.model,
            max_attempts,
            stale_after,
        )
        return Job(**dict(row), redo=True) if row else None

    # Every update below only applies while the worker still holds the claim: `attempts` is the
    # claim's token (each claim bumps it), and `claimed_at` is cleared when the claim ends. So a
    # worker whose clip was reclaimed and taken by another can't overwrite that one's result. Each
    # returns whether it applied.

    async def renew(self, job: Job) -> bool:
        """Show the claim is still in use, so a long clip isn't reclaimed as abandoned."""
        result = await self.pool.execute(
            f"UPDATE clips SET claimed_at = now() WHERE {LEASE}", job.id, job.attempts, _status(job)
        )
        return _applied(result)

    async def complete(self, job: Job, transcription: str) -> bool:
        # `attempts` restarts at 0: on a `done` clip it counts attempts to re-transcribe it.
        result = await self.pool.execute(
            f"""
            UPDATE clips SET status = 'done', transcription = $4, transcribed_model = $5,
                transcribed_at = now(), attempts = 0,
                claimed_at = NULL, retry_at = NULL, last_error = NULL
            WHERE {LEASE}
            """,
            job.id,
            job.attempts,
            _status(job),
            transcription,
            self.model,
        )
        return _applied(result)

    async def fail(
        self, job: Job, error: str, *, max_attempts: int, permanent: bool = False
    ) -> str | None:
        """Record a failed attempt: retry later with backoff, or give up. Returns "pending" (it
        will be retried) or "failed" (given up), or None if the claim was lost. A failed redo
        keeps its old transcript and stays `done`; giving up sets `attempts` to the limit so it
        isn't claimed again."""
        status = "failed" if permanent or job.attempts >= max_attempts else "pending"
        if job.redo:
            result = await self.pool.execute(
                f"""
                UPDATE clips SET last_error = $4, claimed_at = NULL,
                    attempts = CASE WHEN $5 THEN greatest(attempts, $6) ELSE attempts END,
                    retry_at = CASE WHEN $5 THEN NULL ELSE now() + $7::interval END
                WHERE {LEASE}
                """,
                job.id,
                job.attempts,
                _status(job),
                error[:2000],
                status == "failed",
                max_attempts,
                backoff(job.attempts),
            )
        else:
            result = await self.pool.execute(
                f"""
                UPDATE clips SET status = $4::varchar, last_error = $5, claimed_at = NULL,
                    retry_at = CASE WHEN $4::varchar = 'pending' THEN now() + $6::interval END
                WHERE {LEASE}
                """,
                job.id,
                job.attempts,
                _status(job),
                status,
                error[:2000],
                backoff(job.attempts),
            )
        return status if _applied(result) else None

    async def release(self, job: Job) -> bool:
        """Hand a job back untouched (shutting down, or Discord/the model is down): this attempt
        doesn't count."""
        if job.redo:
            result = await self.pool.execute(
                f"""
                UPDATE clips SET claimed_at = NULL, attempts = greatest(attempts - 1, 0)
                WHERE {LEASE}
                """,
                job.id,
                job.attempts,
                _status(job),
            )
        else:
            result = await self.pool.execute(
                f"""
                UPDATE clips SET status = 'pending', claimed_at = NULL,
                    attempts = greatest(attempts - 1, 0)
                WHERE {LEASE}
                """,
                job.id,
                job.attempts,
                _status(job),
            )
        return _applied(result)

    async def mark_deleted(self, job: Job) -> bool:
        result = await self.pool.execute(
            f"""
            UPDATE clips SET deleted = true, status = 'skipped', claimed_at = NULL,
                last_error = 'Discord message or attachment no longer exists'
            WHERE {LEASE}
            """,
            job.id,
            job.attempts,
            _status(job),
        )
        return _applied(result)

    async def update_url(self, job: Job, url: str) -> bool:
        result = await self.pool.execute(
            f"UPDATE clips SET url = $4 WHERE {LEASE}", job.id, job.attempts, _status(job), url
        )
        return _applied(result)

    async def ping(self) -> None:
        await self.pool.fetchval("SELECT 1")

    async def counts(self) -> dict[str, int]:
        rows = await self.pool.fetch("SELECT status, count(*) AS n FROM clips GROUP BY status")
        return {row["status"]: row["n"] for row in rows}

    async def redo_backlog(self, *, max_attempts: int) -> int:
        """How many `done` clips are waiting to be re-transcribed with this worker's model."""
        return await self.pool.fetchval(
            """
            SELECT count(*) FROM clips
            WHERE status = 'done' AND NOT deleted
              AND transcribed_model IS NOT NULL AND transcribed_model <> $1
              AND attempts < $2
            """,
            self.model,
            max_attempts,
        )

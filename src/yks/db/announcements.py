"""Which episodes the watcher has seen, and the announcements waiting to be posted.

Episodes are recorded as seen, and queued for each guild's RSS channel, in one transaction: a
crash can't record an episode without queueing it. Posting is at most once: a row is claimed (its
`claimed_at` set) in its own committed transaction *before* it's posted, and the claim is one
UPDATE, so a second check, or a second bot process, can't take it too. If Discord refused the post
the claim is released and a later delivery tries again; if the bot dies between claiming and
posting, that announcement is never posted, which beats posting it twice. Rows older than
`MAX_AGE` are no longer delivered: an announcement that late is stale news.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from yks.db.models import EpisodeAnnouncement, SeenEpisode

MAX_AGE = timedelta(hours=24)


async def seen_episodes(session: AsyncSession, feed: str) -> tuple[set[str], set[str]]:
    """The keys and the (normalized) titles of the episodes already seen in `feed`."""
    rows = (
        await session.execute(
            select(SeenEpisode.episode_key, SeenEpisode.title).where(SeenEpisode.feed == feed)
        )
    ).all()
    return {key for key, _ in rows}, {title for _, title in rows}


async def record_episodes(
    session: AsyncSession,
    feed: str,
    seen: Iterable[tuple[str, str]],
    announce: Iterable[str],
    guild_ids: Iterable[int],
    now: datetime,
) -> None:
    """Record (key, title) pairs as seen, and queue the `announce` keys for every guild.

    Run both in one transaction. Already recorded rows are left alone.
    """
    seen_rows = [
        {"feed": feed, "episode_key": key, "title": title} for key, title in dict(seen).items()
    ]
    if seen_rows:
        await session.execute(insert(SeenEpisode).on_conflict_do_nothing(), seen_rows)
    queued = [
        {"feed": feed, "episode_key": key, "guild_id": guild_id, "created_at": now}
        for key in dict.fromkeys(announce)
        for guild_id in guild_ids
    ]
    if queued:
        await session.execute(insert(EpisodeAnnouncement).on_conflict_do_nothing(), queued)


async def pending(session: AsyncSession, now: datetime) -> list[EpisodeAnnouncement]:
    """Announcements nobody has claimed yet and that aren't too old, oldest first."""
    return list(
        (
            await session.scalars(
                select(EpisodeAnnouncement)
                .where(
                    EpisodeAnnouncement.claimed_at.is_(None),
                    EpisodeAnnouncement.created_at >= now - MAX_AGE,
                )
                .order_by(
                    EpisodeAnnouncement.created_at,
                    EpisodeAnnouncement.feed,
                    EpisodeAnnouncement.episode_key,
                    EpisodeAnnouncement.guild_id,
                )
            )
        ).all()
    )


async def claim(
    session: AsyncSession, feed: str, episode_key: str, guild_id: int, now: datetime
) -> bool:
    """Claim one announcement. True if this caller got it. Commit before posting.

    A single UPDATE that only matches an unclaimed, fresh row: of two concurrent claimers, the
    second waits for the first's commit, re-checks, and matches nothing.
    """
    claimed = await session.scalar(
        update(EpisodeAnnouncement)
        .where(
            EpisodeAnnouncement.feed == feed,
            EpisodeAnnouncement.episode_key == episode_key,
            EpisodeAnnouncement.guild_id == guild_id,
            EpisodeAnnouncement.claimed_at.is_(None),
            EpisodeAnnouncement.created_at >= now - MAX_AGE,
        )
        .values(claimed_at=now)
        .returning(EpisodeAnnouncement.guild_id)
    )
    return claimed is not None


async def release_claim(session: AsyncSession, feed: str, episode_key: str, guild_id: int) -> None:
    """Undo `claim` after a post that certainly didn't happen, so a later delivery retries."""
    await session.execute(
        update(EpisodeAnnouncement)
        .where(
            EpisodeAnnouncement.feed == feed,
            EpisodeAnnouncement.episode_key == episode_key,
            EpisodeAnnouncement.guild_id == guild_id,
            EpisodeAnnouncement.message_id.is_(None),
        )
        .values(claimed_at=None)
    )


async def set_message_id(
    session: AsyncSession, feed: str, episode_key: str, guild_id: int, message_id: int
) -> None:
    await session.execute(
        update(EpisodeAnnouncement)
        .where(
            EpisodeAnnouncement.feed == feed,
            EpisodeAnnouncement.episode_key == episode_key,
            EpisodeAnnouncement.guild_id == guild_id,
        )
        .values(message_id=message_id)
    )

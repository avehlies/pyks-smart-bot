"""Phase 3 end to end: !latest, !today, !best and the new-episode watcher (needs Postgres)."""

from __future__ import annotations

import asyncio
import re
import socket
import sys
import threading
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import discord
import pytest
from sqlalchemy import select

from yks.bot.client import YKSBot
from yks.bot.cogs.feeds import FEED_UNAVAILABLE
from yks.config import Settings
from yks.db import Database, EpisodeAnnouncement, announcements, guilds
from yks.db.state import LATEST_BONUS_TITLE, LATEST_MAIN_TITLE, get_state, set_state
from yks.feeds import Episode, FeedClient, FeedError, Fetched, fetch_url

from .fakes import FakeChannel, FakeEmoji, FakeGuild, FakeUser, _FakeResponse
from .harness import make_bot, patch_context_send, say

DATA = Path(__file__).parent / "data"
MAIN_URL = "https://feeds.test/main"
BONUS_URL = "https://feeds.test/bonus"

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)  # the fixture feeds are from October 2026


def make_item(
    title: str,
    *,
    guid: str | None = "auto",
    link: str | None = None,
    published: str | None = "Mon, 26 Oct 2026 10:00:00 -0000",
) -> str:
    """An RSS <item>. Distinct titles get distinct guids and links (unless given)."""
    slug = re.sub(r"\W+", "-", title.lower()).strip("-")
    guid = f"guid-{slug}" if guid == "auto" else guid
    parts = [f"<title>{title}</title>", f"<link>{link or f'https://x.test/{slug}'}</link>"]
    if guid:
        parts.append(f'<guid isPermaLink="false">{guid}</guid>')
    if published:
        parts.append(f"<pubDate>{published}</pubDate>")
    parts.append(
        f'<enclosure url="https://rss.art19.com/{slug}.mp3" type="audio/mpeg" length="1"/>'
    )
    return "<item>" + "".join(parts) + "</item>"


NEW_MAIN_ITEM = make_item("Episode 413: The Self-Folding Sock")


class FeedServer:
    """Serves the fixture feeds; tests can edit them or make them fail."""

    def __init__(self) -> None:
        self.feeds = {
            MAIN_URL: (DATA / "main_feed.xml").read_text(),
            BONUS_URL: (DATA / "bonus_feed.xml").read_text(),
        }
        self.down = False

    def add_item(self, url: str, item_xml: str) -> None:
        feed = self.feeds[url]
        first = feed.index("<item>")
        self.feeds[url] = feed[:first] + item_xml.strip() + "\n    " + feed[first:]

    async def fetch(self, url: str, previous: Fetched | None = None) -> Fetched:
        if self.down:
            raise FeedError("Could not fetch feed: HTTP Error 502: Bad Gateway")
        return Fetched(self.feeds[url].encode())


@pytest.fixture
def server() -> FeedServer:
    return FeedServer()


@pytest.fixture
async def bot(
    db: Database,
    database_url: str,
    server: FeedServer,
    clock: dict[str, datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[YKSBot]:
    patch_context_send(monkeypatch)
    settings = Settings(
        _env_file=None, database_url=database_url, main_feed_rss=MAIN_URL, bonus_feed_rss=BONUS_URL
    )
    instance = await make_bot(settings, db)
    # Patched after loading: discord.py re-executes a cog's module when it loads the extension.
    monkeypatch.setattr(sys.modules["yks.bot.cogs.feeds"], "utcnow", lambda: clock["now"])
    cog = instance.get_cog("Feeds")
    cog.watch_feeds.cancel()  # tests drive check_feeds() directly
    cog.deliver_loop.cancel()
    instance.feeds = FeedClient(server.fetch, ttl=0)  # always re-read, so edits show up
    monkeypatch.setattr(instance, "change_presence", AsyncMock())
    yield instance
    await instance.http_client.aclose()


@pytest.fixture
def clock() -> dict[str, datetime]:
    """The watcher's "now", pinned (tests move it through the returned dict)."""
    return {"now": NOW}


@pytest.fixture
def guild() -> FakeGuild:
    names = ("1ohno", "2they", "3did", "40another")  # no "yks" emoji: it is skipped
    return FakeGuild(emojis=[FakeEmoji(name) for name in names])


@pytest.fixture
def channel(guild: FakeGuild) -> FakeChannel:
    return FakeChannel(guild=guild)


def set_today(monkeypatch: pytest.MonkeyPatch, today: date) -> None:
    monkeypatch.setattr(sys.modules["yks.bot.cogs.feeds"], "local_today", lambda tz: today)


# --- !latest --------------------------------------------------------------------------------


async def test_latest_both(bot: YKSBot, channel: FakeChannel) -> None:
    await say(bot, channel, "!latest", FakeUser())
    main, bonus = channel.embeds
    assert main.title == "Your Kickstarter Sucks"
    assert main.fields[0].name == "Episode 412: The Smart Mug For Dogs"
    assert "[ART19](https://rss.art19.com/episodes/412.mp3)" in main.fields[0].value
    assert bonus.title == "Your Kickstarter Sucks (Patreon)"
    assert bonus.fields[0].name == "Patreon Exclusive: Mailbag 88"  # "Live in Nashville" is public


@pytest.mark.parametrize(
    ("arg", "titles"),
    [
        ("main", ["Your Kickstarter Sucks"]),
        ("patreon", ["Your Kickstarter Sucks (Patreon)"]),
        ("PREMIUM", ["Your Kickstarter Sucks (Patreon)"]),
        ("nonsense", ["Your Kickstarter Sucks", "Your Kickstarter Sucks (Patreon)"]),
    ],
)
async def test_latest_feed_choice(
    bot: YKSBot, channel: FakeChannel, arg: str, titles: list[str]
) -> None:
    await say(bot, channel, f"!eps {arg}", FakeUser())
    assert [e.title for e in channel.embeds] == titles


async def test_latest_when_feeds_are_down(
    bot: YKSBot, channel: FakeChannel, server: FeedServer
) -> None:
    server.down = True
    await say(bot, channel, "!latest", FakeUser())
    assert [s.content for s in channel.sent] == [FEED_UNAVAILABLE]


# --- !today ---------------------------------------------------------------------------------


async def test_today(bot: YKSBot, channel: FakeChannel, monkeypatch: pytest.MonkeyPatch) -> None:
    set_today(monkeypatch, date(2026, 10, 25))
    await say(bot, channel, "!today", FakeUser())
    assert [e.title for e in channel.embeds] == ["Oct 25, 2019", "Oct 25, 2021"]
    assert len(channel.sent) == 1  # both in one message


async def test_today_nothing(
    bot: YKSBot, channel: FakeChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_today(monkeypatch, date(2026, 3, 3))
    await say(bot, channel, "!today", FakeUser())
    assert [s.content for s in channel.sent] == ["Nothing happened on this date."]


# --- !best ----------------------------------------------------------------------------------


async def test_best_vote_and_list(bot: YKSBot, channel: FakeChannel) -> None:
    await say(bot, channel, "!best 410", FakeUser())
    await say(bot, channel, "!best 410", FakeUser())
    await say(bot, channel, "!best 1", FakeUser())
    await say(bot, channel, "!best", FakeUser())  # list only
    first, _, _, listing = channel.sent
    assert first.content == "You think **Episode 410** is the best."
    assert first.reply_to is not None
    assert listing.content is None
    embed = listing.kwargs["embed"]
    assert embed.title == "Top 2 Episodes"
    assert [(f.name, f.value) for f in embed.fields] == [
        ("**1.** Ep 410: The Jetpack", "2 votes"),
        ("**2.** Episode 1: Pilot", "1 vote"),
    ]


async def test_best_change_and_no_change(bot: YKSBot, channel: FakeChannel) -> None:
    owner = FakeUser(id=bot.settings.owner_id)  # the owner skips the 30-minute cooldown
    await say(bot, channel, "!best 410", owner)
    await say(bot, channel, "!best 410", owner)
    await say(bot, channel, "!best 101", owner)
    await say(bot, channel, "!best 1", owner)
    assert [s.content for s in channel.sent] == [
        "You think **Episode 410** is the best.",
        "No change.",
        "We already know Episode 101 is the best. This is for all the other ones.",
        "You thought **Episode 410** was the best. Now...\nYou think **Episode 1** is the best.",
    ]
    assert [f.value for f in channel.sent[-1].kwargs["embed"].fields] == ["1 vote"]


async def test_best_rejects_bad_numbers(bot: YKSBot, channel: FakeChannel) -> None:
    await say(bot, channel, "!best 9999", FakeUser())
    await say(bot, channel, "!best 0", FakeUser())
    assert [s.content for s in channel.sent] == ["Not an episode."]


async def test_best_unknown_title_still_counts(bot: YKSBot, channel: FakeChannel) -> None:
    await say(bot, channel, "!best 411", FakeUser())  # not in the feed, but <= latest (412)
    (field,) = channel.sent[0].kwargs["embed"].fields
    assert field.name == "**1.** title not found"


async def test_best_votes_are_per_guild(bot: YKSBot, channel: FakeChannel) -> None:
    await say(bot, channel, "!best 410", FakeUser())
    other = FakeChannel(guild=FakeGuild())
    await say(bot, other, "!best", FakeUser())
    assert other.sent[0].kwargs["embed"].title == "Top 0 Episodes"


# --- watcher --------------------------------------------------------------------------------


@pytest.fixture
async def rss_channel(
    bot: YKSBot, guild: FakeGuild, db: Database, monkeypatch: pytest.MonkeyPatch
) -> FakeChannel:
    target = FakeChannel(guild=guild, name="new-episodes")
    async with db.session() as session:
        await guilds.set_rss_channel(session, guild.id, target.id)
    monkeypatch.setattr(bot, "get_channel", lambda cid: target if cid == target.id else None)
    return target


def failing_send(channel: FakeChannel, error: Exception, times: int = 1) -> list[int]:
    """Make `channel.send` raise `error` the first `times` calls. Returns the call counter."""
    real = channel.send
    calls = [0]

    async def send(*args: object, **kwargs: object) -> object:
        calls[0] += 1
        if calls[0] <= times:
            raise error
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    channel.send = send  # type: ignore[method-assign]
    return calls


def http_error(status: int) -> discord.HTTPException:
    return discord.HTTPException(_FakeResponse(status), "nope")  # type: ignore[arg-type]


def announced_titles(channel: FakeChannel) -> list[str]:
    return [e.fields[0].name for e in channel.embeds]


async def test_first_check_records_without_announcing(
    bot: YKSBot, rss_channel: FakeChannel
) -> None:
    assert await bot.get_cog("Feeds").check_feeds() == []
    assert rss_channel.sent == []
    presence = bot.change_presence.await_args.kwargs
    assert presence["activity"].name == "Bonus: Live in Nashville"
    assert await bot.get_cog("Feeds").check_feeds() == []  # nothing new


async def test_new_main_episode_is_announced(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer, db: Database
) -> None:
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    server.add_item(MAIN_URL, NEW_MAIN_ITEM)
    assert await feeds.check_feeds() == ["main"]
    (sent,) = rss_channel.sent
    assert sent.kwargs["embed"].fields[0].name == "Episode 413: The Self-Folding Sock"
    assert [r.emoji.name for r in sent.message.reactions] == ["1ohno", "2they", "3did", "40another"]
    assert await feeds.check_feeds() == []  # not again
    async with db.session() as session:
        row = await session.scalar(select(EpisodeAnnouncement))
    assert row is not None
    assert row.claimed_at is not None
    assert row.message_id == sent.message.id


async def test_new_bonus_episode_is_announced_unless_public(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer
) -> None:
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()

    # A new main episode cross-posted to Patreon: announced once (as main), not twice.
    server.add_item(MAIN_URL, NEW_MAIN_ITEM)
    server.add_item(BONUS_URL, make_item("Episode 413: The Self-Folding Sock", guid=None))
    assert await feeds.check_feeds() == ["main"]

    server.add_item(BONUS_URL, make_item("Patreon Exclusive: 89", guid=None))
    assert await feeds.check_feeds() == ["bonus"]
    assert rss_channel.embeds[-1].fields[0].name == "Patreon Exclusive: 89"
    assert bot.change_presence.await_args.kwargs["activity"].name == "Patreon Exclusive: 89"


async def test_presence_is_set_again_after_a_new_session(bot: YKSBot) -> None:
    feeds = bot.get_cog("Feeds")
    await feeds.on_ready()  # first connection: nothing to restore yet
    bot.change_presence.assert_not_awaited()
    await feeds.check_feeds()
    assert bot.change_presence.await_count == 1
    await feeds.check_feeds()  # same episode: not set again
    assert bot.change_presence.await_count == 1

    await feeds.on_ready()  # a reconnect that started a new gateway session
    assert bot.change_presence.await_count == 2
    presence = bot.change_presence.await_args.kwargs
    assert presence["activity"].name == "Bonus: Live in Nashville"
    assert presence["status"] is discord.Status.dnd


async def test_failing_presence_does_not_abort_the_check_and_is_retried(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer
) -> None:
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    bot.change_presence.side_effect = RuntimeError("gateway closed")
    server.add_item(BONUS_URL, make_item("Patreon Exclusive: 89", guid=None))
    assert await feeds.check_feeds() == ["bonus"]  # still found and announced
    bot.change_presence.side_effect = None
    bot.change_presence.reset_mock()
    await feeds.check_feeds()
    assert bot.change_presence.await_args.kwargs["activity"].name == "Patreon Exclusive: 89"


async def test_check_survives_feed_outage(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer
) -> None:
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    server.down = True
    assert await feeds.check_feeds() == []
    server.down = False
    server.add_item(MAIN_URL, NEW_MAIN_ITEM)
    assert await feeds.check_feeds() == ["main"]


async def test_failed_post_is_retried_by_a_later_check(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer
) -> None:
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    server.add_item(MAIN_URL, NEW_MAIN_ITEM)
    calls = failing_send(rss_channel, http_error(403))
    assert await feeds.check_feeds() == []  # refused: the claim is released
    assert await feeds.check_feeds() == ["main"]  # the next check (nothing new) retries it
    assert calls[0] == 2
    assert await feeds.check_feeds() == []
    assert announced_titles(rss_channel) == ["Episode 413: The Self-Folding Sock"]


async def test_connection_error_is_retried(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer
) -> None:
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    server.add_item(MAIN_URL, NEW_MAIN_ITEM)
    key = SimpleNamespace(host="discord.com", port=443, is_ssl=True, ssl=True)
    failing_send(rss_channel, aiohttp.ClientConnectorError(key, OSError("unreachable")))  # type: ignore[arg-type]
    assert await feeds.check_feeds() == []
    assert await feeds.deliver_pending() == ["main"]


@pytest.mark.parametrize("error", [http_error(502), RuntimeError("timed out")])
async def test_unsure_failures_are_not_retried(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer, error: Exception
) -> None:
    """The message may have been posted, so it's never posted again."""
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    server.add_item(MAIN_URL, NEW_MAIN_ITEM)
    calls = failing_send(rss_channel, error)
    assert await feeds.check_feeds() == []
    assert await feeds.check_feeds() == []
    assert await feeds.deliver_pending() == []
    assert calls[0] == 1
    assert rss_channel.sent == []


async def test_one_guild_failing_does_not_stop_the_others(
    bot: YKSBot,
    rss_channel: FakeChannel,
    server: FeedServer,
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = FakeChannel(guild=FakeGuild(), name="other")
    async with db.session() as session:
        await guilds.set_rss_channel(session, other.guild.id, other.id)
    monkeypatch.setattr(
        bot, "get_channel", lambda cid: {rss_channel.id: rss_channel, other.id: other}.get(cid)
    )
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    server.add_item(MAIN_URL, NEW_MAIN_ITEM)
    failing_send(rss_channel, RuntimeError("boom"))
    assert await feeds.check_feeds() == ["main"]
    assert rss_channel.sent == []
    assert announced_titles(other) == ["Episode 413: The Self-Folding Sock"]


async def test_several_new_episodes_are_announced_oldest_first_at_most_five(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer
) -> None:
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    for n in range(413, 420):  # 7 new episodes, one per hour, newest last
        date = f"Mon, 26 Oct 2026 0{n - 413}:00:00 -0000"
        server.add_item(MAIN_URL, make_item(f"Episode {n}: Thing", published=date))
    assert await feeds.check_feeds() == ["main"] * 5
    assert announced_titles(rss_channel) == [f"Episode {n}: Thing" for n in range(415, 420)]
    assert await feeds.check_feeds() == []  # the two oldest were recorded, not queued


async def test_old_episodes_are_recorded_but_not_announced(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer
) -> None:
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    server.add_item(
        MAIN_URL, make_item("Episode 411: Old", published="Sat, 10 Oct 2026 10:00:00 -0000")
    )
    server.add_item(MAIN_URL, make_item("Episode 413: Undated", published=None))
    assert await feeds.check_feeds() == ["main"]
    assert announced_titles(rss_channel) == ["Episode 413: Undated"]
    assert await feeds.check_feeds() == []


async def test_edited_title_is_not_announced_again(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer
) -> None:
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    server.feeds[MAIN_URL] = server.feeds[MAIN_URL].replace(
        "The Smart Mug For Dogs", "The Smart Mug For Dog"
    )
    assert await feeds.check_feeds() == []
    assert rss_channel.sent == []


async def test_removing_the_top_item_announces_nothing(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer
) -> None:
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    server.add_item(MAIN_URL, NEW_MAIN_ITEM)
    assert await feeds.check_feeds() == ["main"]
    server.feeds[MAIN_URL] = server.feeds[MAIN_URL].replace(NEW_MAIN_ITEM, "")
    assert await feeds.check_feeds() == []
    assert len(rss_channel.sent) == 1


async def test_changed_guids_with_the_same_titles_are_not_new(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer
) -> None:
    """A podcast host migration re-ids every episode."""
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    server.feeds[MAIN_URL] = server.feeds[MAIN_URL].replace("gid://art19", "gid://newhost")
    assert await feeds.check_feeds() == []
    assert rss_channel.sent == []


async def test_main_outage_does_not_announce_a_public_episode_as_bonus(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer
) -> None:
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    server.add_item(BONUS_URL, make_item("Episode 413: The Self-Folding Sock", guid=None))
    real_fetch = server.fetch

    async def main_down(url: str, previous: Fetched | None = None) -> Fetched:
        if url == MAIN_URL:
            raise FeedError("down")
        return await real_fetch(url, previous)

    bot.feeds = FeedClient(main_down, ttl=0)
    assert await feeds.check_feeds() == []  # nothing recorded either
    bot.feeds = FeedClient(real_fetch, ttl=0)
    server.add_item(MAIN_URL, NEW_MAIN_ITEM)
    assert await feeds.check_feeds() == ["main"]
    assert await feeds.check_feeds() == []
    assert len(rss_channel.sent) == 1


async def test_bonus_episode_ahead_of_main_is_held_for_a_day(
    bot: YKSBot,
    rss_channel: FakeChannel,
    server: FeedServer,
    clock: dict[str, datetime],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Patreon gets public episodes first: wait for the main feed (or 24 hours)."""
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    server.add_item(BONUS_URL, make_item("Episode 413: The Self-Folding Sock", guid=None))
    with caplog.at_level("INFO", logger="yks.bot.cogs.feeds"):
        assert await feeds.check_feeds() == []
    assert "Holding bonus episode" in caplog.text
    clock["now"] = NOW + timedelta(hours=5)
    assert await feeds.check_feeds() == []  # still held

    server.add_item(MAIN_URL, NEW_MAIN_ITEM)  # the main feed catches up
    assert await feeds.check_feeds() == ["main"]
    assert await feeds.check_feeds() == []

    # A different one never shows up in the main feed: announced as bonus after 24 hours.
    server.add_item(BONUS_URL, make_item("Episode 414: Another", guid=None))
    assert await feeds.check_feeds() == []
    clock["now"] = NOW + timedelta(hours=40)
    assert await feeds.check_feeds() == ["bonus"]
    assert announced_titles(rss_channel)[-1] == "Episode 414: Another"


async def test_first_run_holds_nothing(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer
) -> None:
    server.add_item(BONUS_URL, make_item("Episode 413: The Self-Folding Sock", guid=None))
    feeds = bot.get_cog("Feeds")
    assert await feeds.check_feeds() == []  # seeded
    server.add_item(MAIN_URL, NEW_MAIN_ITEM)
    assert await feeds.check_feeds() == ["main"]  # and 413 isn't "new" in the bonus feed


async def test_upgrade_seeds_from_the_legacy_titles(
    bot: YKSBot, rss_channel: FakeChannel, db: Database, clock: dict[str, datetime]
) -> None:
    clock["now"] = datetime(2026, 10, 21, tzinfo=UTC)
    async with db.session() as session:
        await set_state(session, LATEST_MAIN_TITLE, "Ep 410: The Jetpack")
        await set_state(session, LATEST_BONUS_TITLE, "Patreon Exclusive: Mailbag 88")
    feeds = bot.get_cog("Feeds")
    # Above 410 in the main feed: the Nashville bonus (16 Oct) and 412 (19 Oct), oldest first.
    # Above Mailbag 88 in the bonus feed: Nashville, which is public.
    assert await feeds.check_feeds() == ["main", "main"]
    assert announced_titles(rss_channel) == [
        "Bonus: Live in Nashville",
        "Episode 412: The Smart Mug For Dogs",
    ]
    assert await feeds.check_feeds() == []
    async with db.session() as session:  # the legacy keys are left alone
        assert await get_state(session, LATEST_MAIN_TITLE) == "Ep 410: The Jetpack"


async def test_upgrade_with_a_legacy_title_not_in_the_feed_announces_nothing(
    bot: YKSBot, rss_channel: FakeChannel, db: Database
) -> None:
    async with db.session() as session:
        await set_state(session, LATEST_MAIN_TITLE, "Episode 1000: From The Future")
    assert await bot.get_cog("Feeds").check_feeds() == []
    assert rss_channel.sent == []


async def test_channel_set_later_gets_the_pending_announcement(
    bot: YKSBot, guild: FakeGuild, server: FeedServer, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    feeds = bot.get_cog("Feeds")
    async with db.session() as session:
        await guilds.set_rss_channel(session, guild.id, 4242)
    await feeds.check_feeds()
    server.add_item(MAIN_URL, NEW_MAIN_ITEM)
    monkeypatch.setattr(bot, "get_channel", lambda cid: None)  # the channel can't be found
    assert await feeds.check_feeds() == []
    target = FakeChannel(guild=guild)
    async with db.session() as session:
        await guilds.set_rss_channel(session, guild.id, target.id)
    monkeypatch.setattr(bot, "get_channel", lambda cid: target if cid == target.id else None)
    assert await feeds.deliver_pending() == ["main"]
    assert announced_titles(target) == ["Episode 413: The Self-Folding Sock"]


async def test_announcements_older_than_a_day_are_dropped(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer, clock: dict[str, datetime]
) -> None:
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    server.add_item(MAIN_URL, NEW_MAIN_ITEM)
    bot.get_channel = lambda cid: None  # type: ignore[method-assign]
    await feeds.check_feeds()
    clock["now"] = NOW + timedelta(hours=25)
    bot.get_channel = lambda cid: rss_channel  # type: ignore[method-assign]
    assert await feeds.deliver_pending() == []
    assert rss_channel.sent == []


async def test_delivery_does_not_download_feeds_when_nothing_is_pending(
    bot: YKSBot, rss_channel: FakeChannel, server: FeedServer
) -> None:
    feeds = bot.get_cog("Feeds")
    await feeds.check_feeds()
    calls: list[str] = []
    real_fetch = server.fetch

    async def counting(url: str, previous: Fetched | None = None) -> Fetched:
        calls.append(url)
        return await real_fetch(url, previous)

    bot.feeds = FeedClient(counting, ttl=0)
    assert await feeds.deliver_pending() == []
    assert calls == []


async def test_claim_is_atomic(db: Database) -> None:
    async with db.session() as session:
        await announcements.record_episodes(session, "main", [("k", "T")], ["k"], [1], NOW)

    async def take() -> bool:
        async with db.session() as session:
            return await announcements.claim(session, "main", "k", 1, NOW)

    results = await asyncio.gather(*(take() for _ in range(5)))
    assert sorted(results) == [False] * 4 + [True]
    async with db.session() as session:
        await announcements.release_claim(session, "main", "k", 1)
    assert await take()


def test_episode_key_prefers_guid_then_link_then_title() -> None:
    base = {
        "audio_url": None,
        "published": None,
        "summary": "",
        "image_url": None,
        "duration": None,
    }
    assert Episode(title=" A ", link="l", guid="g", **base).key == "g"
    assert Episode(title=" A ", link="l", **base).key == "l"
    assert Episode(title=" A ", link=None, **base).key == "A"


# --- fetch_url failures ---------------------------------------------------------------------


def raw_server(response: bytes) -> tuple[str, socket.socket]:
    """Answers every connection with `response` and closes it."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()

    def serve() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            conn.recv(4096)
            conn.sendall(response)
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    return f"http://127.0.0.1:{listener.getsockname()[1]}/feed.xml", listener


@pytest.mark.parametrize(
    "response",
    [
        b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n<rss>cut off",  # IncompleteRead
        b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: 12\r\n\r\nnot gzipdata!",
        b"garbage\r\n\r\n",  # BadStatusLine
    ],
)
async def test_fetch_url_turns_broken_responses_into_feed_errors(response: bytes) -> None:
    url, listener = raw_server(response)
    try:
        with pytest.raises(FeedError):
            await fetch_url(url)
    finally:
        listener.close()

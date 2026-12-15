"""Podcast feed commands (!latest, !today, !best) and the new-episode watcher."""

from __future__ import annotations

import asyncio
import logging
import random
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

import aiohttp
import discord
from discord.ext import commands, tasks

from yks.bot.checks import MINUTE, user_cooldown
from yks.bot.episodes import (
    ANNOUNCEMENT_EMOJIS,
    FIELD_NAME_LIMIT,
    MAIN_COLOR,
    bonus_episode_embed,
    bonus_latest_embed,
    chunk_embeds,
    episodes_on_this_day,
    main_episode_embed,
    main_latest_embed,
    this_day_embed,
)
from yks.bot.utils import FEED_UNAVAILABLE, find_emoji, local_today, parse_int, truncate
from yks.db import guilds
from yks.db.announcements import (
    claim,
    pending,
    record_episodes,
    release_claim,
    seen_episodes,
    set_message_id,
)
from yks.db.models import EpisodeAnnouncement
from yks.db.state import (
    LATEST_BONUS_TITLE,
    LATEST_EPISODE_NUMBER,
    LATEST_MAIN_TITLE,
    get_state,
    set_state,
)
from yks.db.votes import get_vote, set_vote, vote_totals
from yks.feeds import Episode, Feed, FeedError, normalize_title

if TYPE_CHECKING:
    from yks.bot.client import YKSBot

log = logging.getLogger(__name__)

Which = Literal["main", "bonus", "both"]
FEED_CHOICES: dict[str, Which] = {
    "main": "main",
    "bonus": "bonus",
    "premium": "bonus",
    "patreon": "bonus",
    "both": "both",
}
POLL_MINUTES = 60
DELIVERY_MINUTES = 5
FEED_NAMES: tuple[Which, ...] = ("main", "bonus")
# New episodes older than this aren't announced (a feed that was reorganised, a long outage).
RECENT = timedelta(days=7)
MAX_ANNOUNCED = 5  # per feed per check; the rest are recorded as seen
# A bonus episode this new, numbered past the main feed's latest, waits for the main feed.
HOLD = timedelta(hours=24)


def utcnow() -> datetime:
    """The current time; tests replace it."""
    return datetime.now(UTC)


def rank_totals(
    totals: list[tuple[int, int]], rng: random.Random | None = None
) -> list[tuple[int, int]]:
    """Sort (episode, votes) by votes, descending, breaking ties randomly ("no bias for ties!")."""
    rng = rng or random.Random()
    shuffled = list(totals)
    rng.shuffle(shuffled)
    return sorted(shuffled, key=lambda item: item[1], reverse=True)  # stable: keeps shuffle order


class Feeds(commands.Cog):
    def __init__(self, bot: YKSBot) -> None:
        self.bot = bot
        # The newest bonus title to show (what on_ready restores) and the one actually shown.
        self._presence_title: str | None = None
        self._presence_shown: str | None = None
        self._delivery_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        if self.bot.settings.main_feed_rss or self.bot.settings.bonus_feed_rss:
            self.watch_feeds.start()
            self.deliver_loop.start()
        else:
            log.warning("MAIN_FEED_RSS / BONUS_FEED_RSS not set; new-episode watcher disabled.")

    async def cog_unload(self) -> None:
        self.watch_feeds.cancel()
        self.deliver_loop.cancel()

    # --- feed access ----------------------------------------------------------------------------

    async def _feed(self, url: str) -> Feed | None:
        try:
            return await self.bot.feeds.get(url)
        except FeedError as exc:
            log.warning("Feed unavailable (%s): %s", url[:60], exc)
            return None

    async def main_feed(self) -> Feed | None:
        return await self._feed(self.bot.settings.main_feed_rss)

    async def bonus_feed(self) -> Feed | None:
        return await self._feed(self.bot.settings.bonus_feed_rss)

    async def latest_embeds(self, which: Which) -> list[discord.Embed]:
        # The main feed is needed even for "bonus": bonus episodes that are also public are skipped.
        main, bonus = await asyncio.gather(
            self.main_feed(), self.bonus_feed() if which != "main" else _none()
        )
        embeds: list[discord.Embed | None] = []
        if which in ("main", "both") and main:
            embeds.append(main_latest_embed(main))
        if which in ("bonus", "both") and bonus:
            embeds.append(bonus_latest_embed(bonus, main))
        return [e for e in embeds if e is not None]

    # --- !latest ------------------------------------------------------------------------------

    @commands.command(name="latest", aliases=["eps", "recent"])
    @commands.guild_only()
    async def latest(self, ctx: commands.Context[Any], feed: str = "both") -> None:
        which = FEED_CHOICES.get(feed.lower(), "both")
        embeds = await self.latest_embeds(which)
        if not embeds:
            await ctx.send(FEED_UNAVAILABLE)
            return
        for embed in embeds:
            await ctx.send(embed=embed)

    # --- !today -------------------------------------------------------------------------------

    @commands.command(name="today")
    @commands.guild_only()
    @user_cooldown(MINUTE)
    async def today(self, ctx: commands.Context[Any]) -> None:
        main, bonus = await asyncio.gather(self.main_feed(), self.bonus_feed())
        if main is None and bonus is None:
            await ctx.send(FEED_UNAVAILABLE)
            return
        tz = self.bot.settings.tz
        found = episodes_on_this_day(local_today(tz), tz, main, bonus)
        if not found:
            await ctx.send("Nothing happened on this date.")
            return
        for batch in chunk_embeds(this_day_embed(item, tz) for item in found):
            await ctx.send(embeds=batch)

    # --- !best --------------------------------------------------------------------------------

    @commands.command(name="best")
    @commands.guild_only()
    @user_cooldown(30 * MINUTE)
    async def best(self, ctx: commands.Context[Any], episode: str = "") -> None:
        assert ctx.guild is not None
        number = parse_int(episode)
        main = await self.main_feed()

        prefix = ""
        if number is not None:
            if number < 1:
                return
            if number == 101:
                await ctx.send(
                    "We already know Episode 101 is the best. This is for all the other ones."
                )
                return
            if not await self._episode_exists(number, main):
                await ctx.send("Not an episode.")
                return
            async with self.bot.db.session() as session:
                previous = await get_vote(session, ctx.guild.id, ctx.author.id)
                if previous == number:
                    await ctx.reply("No change.")
                    return
                await set_vote(session, ctx.guild.id, ctx.author.id, number)
            if previous is not None:
                prefix = f"You thought **Episode {previous}** was the best. Now...\n"
            prefix += f"You think **Episode {number}** is the best."

        async with self.bot.db.session() as session:
            ranked = rank_totals(await vote_totals(session, ctx.guild.id))[:10]
        embed = discord.Embed(color=MAIN_COLOR, title=f"Top {len(ranked)} Episodes")
        for place, (ep_number, votes) in enumerate(ranked, start=1):
            found = main.find_episode(ep_number) if main else None
            title = found.title if found else "title not found"
            embed.add_field(
                name=truncate(f"**{place}.** {title}", FIELD_NAME_LIMIT),
                value=f"{votes} vote{'s' if votes != 1 else ''}",
                inline=False,
            )
        await ctx.reply(content=prefix or None, embed=embed)

    async def _episode_exists(self, number: int, main: Feed | None) -> bool:
        """Is `number` at or below the newest known episode number? Refreshes from the feed."""
        async with self.bot.db.session() as session:
            stored = await get_state(session, LATEST_EPISODE_NUMBER)
            latest = int(stored) if stored and stored.isdigit() else 0
            if number <= latest:
                return True
            # Maybe a new episode came out (and it's really good)...
            numbers = [ep.number for ep in main.episodes if ep.number] if main else []
            if numbers and max(numbers) > latest:
                latest = max(numbers)
                await set_state(session, LATEST_EPISODE_NUMBER, str(latest))
        return number <= latest

    # --- new-episode watcher --------------------------------------------------------------------

    @tasks.loop(minutes=POLL_MINUTES)
    async def watch_feeds(self) -> None:
        try:
            await self.check_feeds()
        except Exception:
            log.exception("Feed check failed")

    @watch_feeds.before_loop
    async def _before_watch(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=DELIVERY_MINUTES)
    async def deliver_loop(self) -> None:
        try:
            await self.deliver_pending()
        except Exception:
            log.exception("Delivering announcements failed")

    @deliver_loop.before_loop
    async def _before_deliver(self) -> None:
        await self.bot.wait_until_ready()

    async def check_feeds(self) -> list[Which]:
        """Find episodes not seen before, queue the recent ones for announcing, then deliver
        everything pending (so failures of earlier checks are retried). Returns the feed of each
        episode that at least one message was sent for, main first."""
        now = utcnow()
        main, bonus = await asyncio.gather(self.main_feed(), self.bonus_feed())
        if main is not None:
            await self._find_new("main", main, now, None)
        if bonus is not None:
            if self.bot.settings.main_feed_rss and main is None:
                # Can't tell public episodes from bonus ones without the main feed.
                log.warning("Main feed unavailable; skipping bonus episode detection.")
            else:
                await self._find_new("bonus", bonus, now, main)
            await self._update_presence(bonus)
        return await self.deliver_pending()

    async def _find_new(self, which: Which, feed: Feed, now: datetime, main: Feed | None) -> None:
        """Record the feed's new episodes as seen and queue the recent ones for announcing."""
        async with self.bot.db.session() as session:
            keys, titles = await seen_episodes(session, which)
            first_run = not keys
            legacy = None
            if first_run:
                legacy = await get_state(
                    session, LATEST_MAIN_TITLE if which == "main" else LATEST_BONUS_TITLE
                )
        episodes = list(feed.episodes)
        if first_run:
            # Upgrading: the old watcher stored the newest title. Whatever is above it in the feed
            # came out since, otherwise (or on a fresh install) there's nothing to announce.
            titles_in_feed = [normalize_title(ep.title) for ep in episodes]
            position = titles_in_feed.index(legacy) if legacy in titles_in_feed else 0
            old, episodes = episodes[position:], episodes[:position]
            seen = [(ep.key, normalize_title(ep.title)) for ep in old]
            log.info(
                "First %s feed check: %d episodes recorded, %d new", which, len(old), len(episodes)
            )
        else:
            seen = []

        main_titles = main.titles() if main is not None else set()
        main_numbers = [ep.number for ep in main.episodes if ep.number] if main is not None else []
        queue: list[Episode] = []
        for episode in episodes:
            title = normalize_title(episode.title)
            if episode.key in keys or title in titles:
                if episode.key not in keys:  # same title under a new key: a host migration
                    seen.append((episode.key, title))
                continue
            if which == "bonus" and title in main_titles:
                seen.append((episode.key, title))  # public, announced as a main episode
                continue
            if (
                which == "bonus"
                and not first_run
                and self._maybe_public(episode, main_numbers, now)
            ):
                log.info(
                    "Holding bonus episode %r: probably a public one Patreon got first.", title
                )
                continue
            keys.add(episode.key)
            titles.add(title)
            seen.append((episode.key, title))
            if episode.published is None or now - episode.published <= RECENT:
                queue.append(episode)
            else:
                log.info("Not announcing %s episode %r: too old.", which, title)
        queue = queue[:MAX_ANNOUNCED]  # newest first, as in the feed
        if not seen and not queue:
            return
        async with self.bot.db.session() as session:
            guild_ids = await guilds.guilds_with_rss_channel(session) if queue else []
            await record_episodes(session, which, seen, [ep.key for ep in queue], guild_ids, now)
        for episode in queue:
            log.info("New %s episode: %s", which, episode.title)

    @staticmethod
    def _maybe_public(episode: Episode, main_numbers: list[int], now: datetime) -> bool:
        """A numbered bonus episode ahead of the main feed, under a day old: Patreon gets public
        episodes first, so wait for the main feed rather than call it bonus."""
        return (
            episode.number is not None
            and bool(main_numbers)
            and episode.number > max(main_numbers)
            and episode.published is not None
            and now - episode.published < HOLD
        )

    async def _update_presence(self, bonus: Feed) -> None:
        latest = bonus.latest
        if latest is None:
            return
        title = normalize_title(latest.title)
        if title == self._presence_shown:
            return
        self._presence_title = title  # what on_ready restores, whether or not this succeeds
        await self._show_presence()

    async def _show_presence(self) -> None:
        """Show "Listening to <latest bonus episode>", with Do Not Disturb. A failure is logged
        and the next check tries again."""
        title = self._presence_title
        if title is None:
            return
        try:
            await self.bot.change_presence(
                status=discord.Status.dnd,
                activity=discord.Activity(type=discord.ActivityType.listening, name=title),
            )
        except Exception:
            log.exception("Could not set the presence")
            self._presence_shown = None
        else:
            self._presence_shown = title

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # A reconnect with a new gateway session (on_ready; a resumed one keeps it) sends the
        # presence the client was created with, which is none: discord.py's change_presence()
        # doesn't update that. Set it again, or it stays blank until the next new episode.
        if self._presence_title is not None:
            log.info("Reconnected; setting the presence again.")
            await self._show_presence()

    # --- delivery -------------------------------------------------------------------------------

    async def deliver_pending(self) -> list[Which]:
        """Post the queued announcements. Returns the feed of each episode that at least one
        message was sent for, main first.

        A row stays pending (and is retried by the next delivery) when something is missing: the
        feed, the episode in it, the guild's channel. Otherwise it's claimed before posting; see
        yks.db.announcements for what happens to the claim afterwards.
        """
        async with self._delivery_lock:
            now = utcnow()
            async with self.bot.db.session() as session:
                rows = await pending(session, now)
            if not rows:
                return []
            feeds: dict[str, Feed | None] = {}
            for name in sorted({row.feed for row in rows}):
                feeds[name] = await (self.main_feed() if name == "main" else self.bonus_feed())
            found: dict[tuple[str, str], Episode] = {}
            for row in rows:
                feed = feeds[row.feed]
                episode = (
                    next((e for e in feed.episodes if e.key == row.episode_key), None)
                    if feed
                    else None
                )
                if episode is not None:
                    found[(row.feed, row.episode_key)] = episode
                elif feed is not None:
                    log.warning(
                        "Episode %s is no longer in the %s feed.", row.episode_key, row.feed
                    )
            oldest = datetime.min.replace(tzinfo=UTC)
            ordered = sorted(
                (row for row in rows if (row.feed, row.episode_key) in found),
                key=lambda row: (
                    found[(row.feed, row.episode_key)].published or oldest,
                    row.created_at,
                ),
            )
            sent: set[tuple[str, str]] = set()
            for row in ordered:
                episode = found[(row.feed, row.episode_key)]
                feed = feeds[row.feed]
                assert feed is not None
                try:
                    if await self._deliver(row, feed.title, episode, now):
                        sent.add((row.feed, row.episode_key))
                except Exception:
                    log.exception(
                        "Could not announce %s episode %s in guild %s",
                        row.feed, row.episode_key, row.guild_id,
                    )  # fmt: skip
            return [
                which
                for which in ("main", "bonus")
                for (name, _) in found
                if name == which and (name, _) in sent
            ]  # type: ignore[misc]

    async def _deliver(
        self, row: EpisodeAnnouncement, feed_title: str, episode: Episode, now: datetime
    ) -> bool:
        """Claim and post one announcement. True if a message was sent."""
        async with self.bot.db.session() as session:
            channel_id = await guilds.get_rss_channel_id(session, row.guild_id)
        if channel_id is None:
            log.info("Guild %s has no RSS channel; announcement stays pending.", row.guild_id)
            return False
        channel = self.bot.get_channel(channel_id)
        if channel is None or not hasattr(channel, "send"):
            log.warning("RSS channel %s not found; announcement stays pending.", channel_id)
            return False
        async with self.bot.db.session() as session:
            if not await claim(session, row.feed, row.episode_key, row.guild_id, now):
                return False  # someone else has it
        embed = (main_episode_embed if row.feed == "main" else bonus_episode_embed)(
            feed_title, episode
        )
        try:
            message = await channel.send(embed=embed)
        except (discord.HTTPException, aiohttp.ClientConnectorError) as exc:
            status = getattr(exc, "status", 0)
            if status >= 500:
                log.error(
                    "Discord error (HTTP %s) announcing %s in channel %s; it may have been posted,"
                    " so it won't be retried.",
                    status, episode.title, channel_id,
                )  # fmt: skip
                return False
            # Refused (4xx) or never reached Discord: nothing was posted.
            log.error(
                "Could not announce %s in channel %s (%s); it will be retried.",
                episode.title, channel_id, exc,
            )  # fmt: skip
            async with self.bot.db.session() as session:
                await release_claim(session, row.feed, row.episode_key, row.guild_id)
            return False
        async with self.bot.db.session() as session:
            await set_message_id(session, row.feed, row.episode_key, row.guild_id, message.id)
        await self._react(message, getattr(channel, "guild", None))
        return True

    async def _react(self, message: discord.Message, guild: discord.Guild | None) -> None:
        for name in ANNOUNCEMENT_EMOJIS:
            emoji = find_emoji(guild, name)
            if emoji is None:
                continue
            try:
                await message.add_reaction(emoji)
            except discord.HTTPException:
                log.warning("Could not add reaction %s", name)


async def _none() -> None:
    return None


async def setup(bot: YKSBot) -> None:
    await bot.add_cog(Feeds(bot))

"""Phase 8: !listen voice playback, with fake voice connections and audio."""

from __future__ import annotations

import asyncio
import random
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import httpx
import pytest

from yks.bot.client import YKSBot
from yks.bot.listen import (
    TrackedSource,
    colon_time,
    parse_duration_ms,
    progress_field,
    select_episode,
    short_time,
    title_fields,
)
from yks.bot.utils import FEED_UNAVAILABLE
from yks.config import Settings
from yks.db import Database
from yks.feeds import Episode, Feed, FeedClient, FeedError, Fetched, parse_feed

from .fakes import (
    BOT_USER_ID,
    FakeAudio,
    FakeChannel,
    FakeGuild,
    FakeMember,
    FakeUser,
    FakeVoiceChannel,
)
from .harness import make_bot, patch_context_send, say

DATA = Path(__file__).parent / "data"
MAIN_URL = "https://feeds.test/main"
AUDIO = b"ID3 fake mp3"


# --- pure helpers ---------------------------------------------------------------------------


def test_durations_and_times() -> None:
    assert parse_duration_ms("01:12:34") == (3600 + 12 * 60 + 34) * 1000
    assert parse_duration_ms("58:01") == (58 * 60 + 1) * 1000
    assert parse_duration_ms("3600") == 3_600_000
    assert parse_duration_ms(None) == 0
    assert parse_duration_ms("soon") == 0
    assert [colon_time(ms) for ms in (0, 65_000, 3_723_000)] == ["0:00", "1:05", "1:02:03"]
    assert [short_time(ms) for ms in (45_000, 83_456, 3_723_000)] == ["45s", "1m 23s", "1h 2m 3s"]


def test_progress_field() -> None:
    assert progress_field(0, 60_000) == ("Progress (0:00 / 1:00)", "\\|🟢" + "-" * 24 + "\\|")
    name, value = progress_field(30_000, 60_000)
    assert name == "Progress (0:30 / 1:00)"
    assert value == "\\|||" + "-" * 13 + "||🟢" + "-" * 11 + "\\|"  # ceil(50 / 4) = 13 played
    assert progress_field(999_999, 60_000)[1].count("-") == 24  # never past the end
    assert progress_field(5_000, 0)[0] == "Progress (0:05 / ?)"


def test_title_fields() -> None:
    assert title_fields("Episode 412: The Smart Mug For Dogs") == (
        "Episode 412",
        "The Smart Mug For Dogs",
    )
    assert title_fields("Ep 410: The Jetpack") == ("Episode 410", "The Jetpack")
    assert title_fields("Live in Nashville") == ("Now playing", "Live in Nashville")


def test_select_episode() -> None:
    feed = parse_feed((DATA / "main_feed.xml").read_bytes())
    assert select_episode(feed, action="play", number=0).episode.title.startswith("Episode 412")
    assert select_episode(feed, action="play", number=101).episode.title.startswith("Episode 101")
    missing = select_episode(feed, action="play", number=999)
    assert (missing.episode, missing.requested) == (None, 999)
    picks = {
        select_episode(feed, action="random", number=0, rng=random.Random(seed)).episode.title
        for seed in range(30)
    }
    # Random picks only numbered episodes (never the "Bonus: Live in Nashville" item).
    assert picks <= {
        ep.title for ep in feed.episodes if ":" in ep.title and "Bonus" not in ep.title
    }
    assert len(picks) > 1


def test_select_episode_prefers_the_exact_number() -> None:
    def episode(title: str) -> Episode:
        return Episode(title, None, "https://a.test/x.mp3", None, "", None, None)

    feed = Feed(
        "Main",
        (
            episode("Episode 301: Toy Story 3: The Reckoning"),
            episode("Episode 3: The Beginning"),
            episode("Live show 7: Nashville"),  # no episode number of its own
        ),
    )
    assert select_episode(feed, action="play", number=3).episode.title.startswith("Episode 3:")
    assert select_episode(feed, action="play", number=7).episode.title.startswith("Live show 7")
    assert select_episode(feed, action="play", number=4).episode is None


def test_tracked_source_counts_frames() -> None:
    source = TrackedSource(FakeAudio(frames=3))
    while source.read():
        pass
    assert source.position_ms == 60
    source.cleanup()
    assert source.inner.cleaned_up


# --- the cog --------------------------------------------------------------------------------


@pytest.fixture
def guild() -> FakeGuild:
    return FakeGuild()


@pytest.fixture
def channel(guild: FakeGuild) -> FakeChannel:
    return FakeChannel(guild=guild, name="podcast-chat")


@pytest.fixture
def voice_channel() -> FakeVoiceChannel:
    return FakeVoiceChannel(name="Listening Party")


@pytest.fixture
def listener(guild: FakeGuild, voice_channel: FakeVoiceChannel) -> FakeMember:
    member = FakeMember(guild=guild)
    member.voice = SimpleNamespace(channel=voice_channel)  # type: ignore[attr-defined]
    return member


@pytest.fixture
def gate() -> asyncio.Event:
    """Downloads of ".../slow.mp3" wait until this is set."""
    return asyncio.Event()


@pytest.fixture
async def bot(monkeypatch: pytest.MonkeyPatch, gate: asyncio.Event) -> AsyncIterator[YKSBot]:
    patch_context_send(monkeypatch)
    settings = Settings(_env_file=None, main_feed_rss=MAIN_URL)
    db = Database(settings.database_url)  # unused
    instance = await make_bot(settings, db)
    instance.get_cog("Feeds").watch_feeds.cancel()
    instance.get_cog("Tallies").prune_mailbag.cancel()

    async def fetch(url: str, previous: Fetched | None = None) -> Fetched:
        assert url == MAIN_URL
        return Fetched((DATA / "main_feed.xml").read_bytes())

    async def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/slow.mp3"):
            await gate.wait()
        if str(request.url).endswith("/broken.mp3"):
            return httpx.Response(500)
        if str(request.url).endswith("/huge.mp3"):
            return httpx.Response(200, headers={"content-length": str(2**40)}, content=AUDIO)
        return httpx.Response(200, content=AUDIO)

    await instance.http_client.aclose()
    instance.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    instance.feeds = FeedClient(fetch)
    listen = instance.get_cog("Listen")
    monkeypatch.setattr(listen, "make_source", lambda path: FakeAudio(frames=500))
    yield instance
    await instance.http_client.aclose()
    await db.dispose()


def cog(bot: YKSBot) -> Any:
    return bot.get_cog("Listen")


async def settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def contents(channel: FakeChannel) -> list[str | None]:
    return [s.content for s in channel.sent]


async def test_needs_a_voice_channel(bot: YKSBot, channel: FakeChannel, guild: FakeGuild) -> None:
    await say(bot, channel, "!listen", FakeMember(guild=guild))
    assert contents(channel) == ["Please join a voice channel first."]


async def test_nothing_playing(bot: YKSBot, channel: FakeChannel, listener: FakeMember) -> None:
    for action in ("pause", "stop", "bogus"):
        await say(bot, channel, f"!listen {action}", FakeUser())
    assert contents(channel) == ["Nothing playing."] * 3


async def test_unknown_episode(bot: YKSBot, channel: FakeChannel, listener: FakeMember) -> None:
    await say(bot, channel, "!listen play 999", listener)
    assert contents(channel) == ["Couldn't find episode 999."]


async def test_play_session_lifecycle(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, listener: FakeMember,
    voice_channel: FakeVoiceChannel,
) -> None:  # fmt: skip
    await say(bot, channel, "!listen play 410", listener)
    session = cog(bot).sessions[guild.id]
    (voice,) = voice_channel.clients
    assert voice.is_playing()
    assert session.temp_path.read_bytes() == AUDIO
    downloading, now_playing = channel.sent
    assert downloading.content == "Downloading episode..."
    embed = now_playing.kwargs["embed"]
    assert embed.title == "Now playing in Listening Party"
    assert (embed.fields[0].name, embed.fields[0].value) == ("Episode 410", "The Jetpack")
    assert embed.fields[1].name == "Progress (0:00 / 58:01)"
    assert [r.emoji for r in now_playing.message.reactions] == ["⏸", "⏹", "▶️"]

    for _ in range(150):  # 3 seconds of audio
        session.source.read()
    await say(bot, channel, "!listen random", FakeUser())
    await say(bot, channel, "!listen pause", FakeUser())
    assert voice.is_paused()
    await say(bot, channel, "!listen play", FakeUser())
    assert voice.is_playing()
    await say(bot, channel, "!listen dance", FakeUser())
    status = session.status
    assert [e["content"] for e in status.edits] == [
        "Paused at 3s.",
        "Resuming.",
        "Not a valid option for the command `!listen`.",
    ]
    assert status.content == "Not a valid option for the command `!listen`."

    await say(bot, channel, "!listen stop", FakeUser())
    await settle()
    assert status.content == "Finished playing episode."
    assert guild.id not in cog(bot).sessions
    assert not voice.connected
    assert not session.temp_path.exists()


async def test_quick_end_reports_failure(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, listener: FakeMember,
    voice_channel: FakeVoiceChannel,
) -> None:  # fmt: skip
    await say(bot, channel, "!listen", listener)
    session = cog(bot).sessions[guild.id]
    voice_channel.clients[0].finish(None)  # ended before 2 s of audio
    await settle()
    assert channel.sent[-1].content == (
        "Playback failed to start (stream may be unavailable or invalid)."
    )
    assert session.finished.is_set()


async def test_player_error(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, listener: FakeMember,
    voice_channel: FakeVoiceChannel,
) -> None:  # fmt: skip
    await say(bot, channel, "!listen", listener)
    voice_channel.clients[0].finish(RuntimeError("ffmpeg died"))
    await settle()
    assert channel.sent[-1].content == "Playback error."
    assert guild.id not in cog(bot).sessions


async def test_download_failure(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, listener: FakeMember,
    voice_channel: FakeVoiceChannel,
) -> None:  # fmt: skip
    await say(bot, channel, "!listen url https://cdn.test/broken.mp3", FakeUser())  # not owner
    assert channel.sent == [] and voice_channel.clients == []
    owner = FakeMember(id=bot.settings.owner_id, guild=guild)
    owner.voice = SimpleNamespace(channel=voice_channel)  # type: ignore[attr-defined]
    await say(bot, channel, "!listen url https://cdn.test/broken.mp3", owner)
    assert contents(channel) == [
        "Downloading episode...",
        "Could not download audio. Check bot logs.",
    ]
    assert not voice_channel.clients[0].connected
    assert guild.id not in cog(bot).sessions


async def test_download_refuses_huge_files(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, voice_channel: FakeVoiceChannel
) -> None:
    owner = FakeMember(id=bot.settings.owner_id, guild=guild)
    owner.voice = SimpleNamespace(channel=voice_channel)  # type: ignore[attr-defined]
    await say(bot, channel, "!listen url https://cdn.test/huge.mp3", owner)
    assert contents(channel)[-1] == "Could not download audio. Check bot logs."
    assert guild.id not in cog(bot).sessions


async def test_voice_connect_failure(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, listener: FakeMember,
    voice_channel: FakeVoiceChannel,
) -> None:  # fmt: skip
    voice_channel.fail = True
    await say(bot, channel, "!listen", listener)
    assert contents(channel) == ["Failed to join the voice channel"]
    assert guild.id not in cog(bot).sessions


def raw_reaction(
    session: Any, emoji: str, member: Any, *, message_id: int | None = None
) -> SimpleNamespace:
    """A raw reaction-add event on the "Now playing" message (what discord.py dispatches)."""
    return SimpleNamespace(
        emoji=discord.PartialEmoji(name=emoji),
        message_id=message_id or session.now_playing.id,
        channel_id=session.text_channel.id,
        guild_id=session.guild_id,
        user_id=member.id,
        member=member,
    )


async def test_reaction_controls(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, listener: FakeMember,
    voice_channel: FakeVoiceChannel, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    await say(bot, channel, "!listen", listener)
    session = cog(bot).sessions[guild.id]
    voice = voice_channel.clients[0]
    user = FakeMember(name="dave", guild=guild)

    def react(emoji: str, member: Any = user, **kwargs: Any) -> Any:
        return cog(bot).on_raw_reaction_add(raw_reaction(session, emoji, member, **kwargs))

    await react("⏸", FakeMember(bot=True, guild=guild))  # bots ignored
    await react("⏸", FakeMember(id=BOT_USER_ID, bot=True, guild=guild))  # and the bot itself
    assert voice.is_playing()
    await react("⏸")
    assert voice.is_paused()
    await react("⏸", message_id=1)  # not on the "Now playing" message
    await react("▶")
    assert voice.is_playing()
    await react("▶️")  # with the variation selector
    # The first reply ("Paused at 0s.") is a reply to "Now playing"; later ones edit it.
    assert [e["content"] for e in session.status.edits] == ["Resuming."]
    assert [s.content for s in channel.sent if s.reply_to == session.now_playing.id] == [
        "Paused at 0s."
    ]

    # Stop asks first; declining (or no answer) keeps playing.
    answers = iter(["❌", "✅"])

    async def wait_for(event: str, *, check: Any, **_: Any) -> Any:
        prompt = channel.sent[-1].message
        answer = SimpleNamespace(emoji=next(answers), message=prompt)
        assert check(answer, user)
        assert not check(answer, FakeUser())  # only the person who asked can answer
        return answer, user

    monkeypatch.setattr(bot, "wait_for", wait_for)
    await react("⏹")
    assert voice.is_playing()
    assert channel.sent[-1].content == "Are you sure you want to stop?"
    assert channel.sent[-1].message.deleted
    await react("⏹")
    await settle()
    assert f"Stopped by {user.mention}" in contents(channel)
    assert guild.id not in cog(bot).sessions


async def test_reactions_from_blocked_users_and_dms_are_ignored(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, listener: FakeMember,
    voice_channel: FakeVoiceChannel,
) -> None:  # fmt: skip
    await say(bot, channel, "!listen", listener)
    session = cog(bot).sessions[guild.id]
    blocked = FakeMember(guild=guild)
    bot.settings.blocked_user_ids = frozenset({blocked.id})
    await cog(bot).on_raw_reaction_add(raw_reaction(session, "⏸", blocked))
    event = raw_reaction(session, "⏸", FakeMember(guild=guild))
    event.member = None  # no member: can't tell who it is
    await cog(bot).on_raw_reaction_add(event)
    event.guild_id = None
    await cog(bot).on_raw_reaction_add(event)
    assert voice_channel.clients[0].is_playing()


async def test_sessions_are_per_guild(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, listener: FakeMember
) -> None:
    await say(bot, channel, "!listen", listener)
    other_guild = FakeGuild()
    other_channel = FakeChannel(guild=other_guild)
    other = FakeMember(guild=other_guild)
    other.voice = SimpleNamespace(channel=FakeVoiceChannel())  # type: ignore[attr-defined]
    await say(bot, other_channel, "!listen play 101", other)
    assert set(cog(bot).sessions) == {guild.id, other_guild.id}


# --- stopping, failing and unloading mid-start --------------------------------------------------


@pytest.fixture
def owner(guild: FakeGuild, bot: YKSBot, voice_channel: FakeVoiceChannel) -> FakeMember:
    member = FakeMember(id=bot.settings.owner_id, guild=guild)
    member.voice = SimpleNamespace(channel=voice_channel)  # type: ignore[attr-defined]
    return member


async def start_slow(
    bot: YKSBot, channel: FakeChannel, owner: FakeMember, guild: FakeGuild
) -> tuple[asyncio.Task[None], Any]:
    """Run `!listen url .../slow.mp3` in the background, until it waits on the download."""
    task = asyncio.create_task(say(bot, channel, "!listen url https://cdn.test/slow.mp3", owner))
    for _ in range(50):
        await asyncio.sleep(0)
        if guild.id in cog(bot).sessions and cog(bot).sessions[guild.id].download is not None:
            break
    session = cog(bot).sessions[guild.id]
    await settle()
    assert not session.download.done()
    return task, session


async def test_stop_while_downloading(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, owner: FakeMember,
    voice_channel: FakeVoiceChannel, gate: asyncio.Event,
) -> None:  # fmt: skip
    task, session = await start_slow(bot, channel, owner, guild)
    await say(bot, channel, "!listen stop", FakeUser())
    await asyncio.wait_for(task, 5)  # the start command ends instead of waiting for the file
    gate.set()
    await settle()
    assert contents(channel) == ["Downloading episode...", "Stopped."]
    assert session.download.cancelled()
    assert guild.id not in cog(bot).sessions
    (voice,) = voice_channel.clients
    assert not voice.connected and voice.source is None  # never started playing
    assert not session.temp_path.exists()


async def test_pause_and_play_while_downloading(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, owner: FakeMember, gate: asyncio.Event
) -> None:
    task, session = await start_slow(bot, channel, owner, guild)
    await say(bot, channel, "!listen pause", FakeUser())
    await say(bot, channel, "!listen play", FakeUser())
    await say(bot, channel, "!listen play 5", FakeUser())
    assert contents(channel)[1:] == [
        "Still downloading the episode.",
        "Still downloading the episode.",
        "Stop the current episode first.",
    ]
    gate.set()
    await asyncio.wait_for(task, 5)
    assert session.source is not None  # and the download carried on


async def test_stop_as_the_download_finishes(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, owner: FakeMember,
    voice_channel: FakeVoiceChannel, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    real_download = cog(bot)._download

    async def download_then_stop(url: str, path: Path) -> None:
        await real_download(url, path)
        # The download is complete, but the command hasn't resumed yet: a stop lands here.
        await cog(bot).sessions[guild.id].voice.disconnect()
        await cog(bot)._teardown(cog(bot).sessions[guild.id])

    monkeypatch.setattr(cog(bot), "_download", download_then_stop)
    await say(bot, channel, "!listen url https://cdn.test/a.mp3", owner)
    assert voice_channel.clients[0].source is None  # playback never started
    assert guild.id not in cog(bot).sessions
    assert contents(channel) == ["Downloading episode..."]


async def test_cancelling_the_command_cleans_up(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, owner: FakeMember,
    voice_channel: FakeVoiceChannel,
) -> None:  # fmt: skip
    task, session = await start_slow(bot, channel, owner, guild)
    task.cancel()
    await task  # (discord.py swallows the cancellation of a command)
    assert guild.id not in cog(bot).sessions
    assert not voice_channel.clients[0].connected
    assert not session.temp_path.exists()


async def test_unloading_the_cog_tears_down_sessions(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, owner: FakeMember,
    voice_channel: FakeVoiceChannel, listener: FakeMember,
) -> None:  # fmt: skip
    task, downloading = await start_slow(bot, channel, owner, guild)
    other_guild = FakeGuild()
    other_voice = FakeVoiceChannel()
    other = FakeMember(guild=other_guild)
    other.voice = SimpleNamespace(channel=other_voice)  # type: ignore[attr-defined]
    await say(bot, FakeChannel(guild=other_guild), "!listen play 101", other)
    playing = cog(bot).sessions[other_guild.id]
    await bot.remove_cog("Listen")
    await asyncio.wait_for(task, 5)
    assert cog(bot) is None
    assert downloading.download.cancelled()
    for session, voice in (
        (downloading, voice_channel.clients[0]),
        (playing, other_voice.clients[0]),
    ):
        assert not voice.connected
        assert not session.temp_path.exists()


class Recorder:
    """Records whether voice was still connected when the error message went out."""

    def __init__(self, channel: FakeChannel, voice_channel: FakeVoiceChannel) -> None:
        self.connected_at_send: list[bool] = []
        original = channel.send

        async def send(content: Any = None, **kwargs: Any) -> Any:
            if content and content.startswith("Could not"):
                self.connected_at_send.append(voice_channel.clients[0].connected)
            return await original(content, **kwargs)

        channel.send = send  # type: ignore[method-assign]


@pytest.mark.parametrize("failing", ["play", "make_source", "mkstemp"])
async def test_start_failure_after_connecting_cleans_up(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, listener: FakeMember,
    voice_channel: FakeVoiceChannel, monkeypatch: pytest.MonkeyPatch, failing: str,
) -> None:  # fmt: skip
    created: list[Path] = []
    real_mkstemp = tempfile.mkstemp

    def mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
        if failing == "mkstemp":
            raise OSError("disk full")
        fd, name = real_mkstemp(*args, **kwargs)
        created.append(Path(name))
        return fd, name

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise discord.ClientException("Already playing audio or not connected.")

    monkeypatch.setattr(tempfile, "mkstemp", mkstemp)
    if failing == "make_source":
        monkeypatch.setattr(cog(bot), "make_source", boom)
    if failing == "play":
        monkeypatch.setattr("tests.fakes.FakeVoiceClient.play", boom)
    recorder = Recorder(channel, voice_channel)
    await say(bot, channel, "!listen", listener)
    assert contents(channel)[-1] == "Could not start playback. Check bot logs."
    assert recorder.connected_at_send == [False]  # torn down before the message
    assert not voice_channel.clients[0].connected
    assert guild.id not in cog(bot).sessions
    assert all(not path.exists() for path in created)


async def test_error_message_failing_is_ignored(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, listener: FakeMember,
    voice_channel: FakeVoiceChannel, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise discord.ClientException("no")

    async def send(content: Any = None, **kwargs: Any) -> Any:
        raise discord.HTTPException(SimpleNamespace(status=500, reason="x"), "down")

    monkeypatch.setattr(cog(bot), "make_source", boom)
    monkeypatch.setattr(channel, "send", send)
    await say(bot, channel, "!listen", listener)  # doesn't raise
    assert not voice_channel.clients[0].connected
    assert guild.id not in cog(bot).sessions


async def test_failing_now_playing_message_keeps_playing(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, listener: FakeMember,
    voice_channel: FakeVoiceChannel, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    original = channel.send

    async def send(content: Any = None, **kwargs: Any) -> Any:
        if "embed" in kwargs:
            raise discord.HTTPException(SimpleNamespace(status=500, reason="x"), "down")
        return await original(content, **kwargs)

    monkeypatch.setattr(channel, "send", send)
    await say(bot, channel, "!listen", listener)
    assert voice_channel.clients[0].is_playing()
    assert guild.id in cog(bot).sessions


async def test_unexpected_send_failure_after_playing_tears_down(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, listener: FakeMember,
    voice_channel: FakeVoiceChannel, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    original = channel.send

    async def send(content: Any = None, **kwargs: Any) -> Any:
        if "embed" in kwargs:
            raise RuntimeError("boom")
        return await original(content, **kwargs)

    monkeypatch.setattr(channel, "send", send)
    await say(bot, channel, "!listen", listener)
    assert not voice_channel.clients[0].connected
    assert guild.id not in cog(bot).sessions
    assert contents(channel)[-1] == "Could not start playback. Check bot logs."


async def test_odd_digits_and_feed_errors(
    bot: YKSBot, channel: FakeChannel, guild: FakeGuild, listener: FakeMember
) -> None:
    await say(bot, channel, "!listen play ²", listener)  # str.isdigit() accepts it, int() doesn't
    assert cog(bot).sessions[guild.id].episode.title.startswith("Episode 412")
    await say(bot, channel, "!listen stop", FakeUser())
    await settle()
    assert guild.id not in cog(bot).sessions
    listener = FakeMember(guild=guild)  # not the same user: that would hit the cooldown
    listener.voice = SimpleNamespace(channel=FakeVoiceChannel())  # type: ignore[attr-defined]

    async def fail(url: str, previous: Fetched | None = None) -> Fetched:
        raise FeedError("down")

    bot.feeds = FeedClient(fail)
    await say(bot, channel, "!listen play 5", listener)
    assert contents(channel)[-1] == FEED_UNAVAILABLE

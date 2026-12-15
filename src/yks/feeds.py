"""Podcast RSS feeds: fetching, parsing, and a short-lived cache.

The TS bot re-downloaded both feeds on every command. Here each URL is fetched at most once per
`ttl` seconds (then revalidated with a conditional request), and concurrent requests for the same
URL share one download.
"""

from __future__ import annotations

import asyncio
import calendar
import gzip
import html
import http.client
import logging
import re
import time
import unicodedata
import urllib.error
import urllib.request
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import feedparser
import httpx

log = logging.getLogger(__name__)

USER_AGENT = "YKS-Smart-Bot/2 (+https://github.com/avehlies/pyks-smart-bot)"

# "Episode 123: ..." / "Ep 12: ..." (same alternatives as the TS bot).
EPISODE_NUMBER = re.compile(r"\b(?:Episode|Ep)\.? ?(\d+)", re.IGNORECASE)
_TAGS = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"[ \t]+")


class FeedError(Exception):
    """The feed could not be fetched or parsed."""


def normalize_title(title: str) -> str:
    """Compare titles the way the TS bot did (`normalize().trim()`)."""
    return unicodedata.normalize("NFC", title).strip()


@dataclass(frozen=True)
class Episode:
    title: str
    link: str | None
    audio_url: str | None
    published: datetime | None
    summary: str
    image_url: str | None
    duration: str | None
    # The feed entry's `id`/`guid`. Absent in some feeds (Patreon's), and can change when the
    # show moves podcast hosts, so see `key` and the title check in the watcher.
    guid: str | None = None

    @property
    def key(self) -> str:
        """What identifies the episode in the announcements tables: guid, else link, else title."""
        return self.guid or self.link or normalize_title(self.title)

    @property
    def number(self) -> int | None:
        match = EPISODE_NUMBER.search(self.title)
        return int(match.group(1)) if match else None

    def is_episode(self, number: int) -> bool:
        """True if the title is "Ep N: ..." or "Episode N: ..." (how !best finds titles)."""
        return f"Ep {number}:" in self.title or f"Episode {number}:" in self.title


@dataclass(frozen=True)
class Feed:
    title: str
    episodes: tuple[Episode, ...]

    @property
    def latest(self) -> Episode | None:
        return self.episodes[0] if self.episodes else None

    def find_episode(self, number: int) -> Episode | None:
        return next((ep for ep in self.episodes if ep.is_episode(number)), None)

    def titles(self) -> set[str]:
        return {normalize_title(ep.title) for ep in self.episodes}


def _plain_text(value: str) -> str:
    """HTML description -> plain text, like rss-parser's `contentSnippet`."""
    text = re.sub(r"<br\s*/?>|</p>", "\n", value, flags=re.IGNORECASE)
    text = html.unescape(_TAGS.sub("", text))
    lines = [_SPACE.sub(" ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _published(entry: feedparser.FeedParserDict) -> datetime | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    return datetime.fromtimestamp(calendar.timegm(parsed), tz=UTC)


def _episode(entry: feedparser.FeedParserDict) -> Episode:
    audio = next(
        (
            e.get("href")
            for e in entry.get("enclosures", [])
            if str(e.get("type", "")).startswith("audio")
        ),
        None,
    ) or next((e.get("href") for e in entry.get("enclosures", [])), None)
    content = entry.get("content") or []
    description = entry.get("summary") or (content[0].get("value") if content else "") or ""
    image = entry.get("image") or {}
    return Episode(
        title=str(entry.get("title", "")).strip(),
        link=entry.get("link"),
        audio_url=audio,
        published=_published(entry),
        summary=_plain_text(description),
        image_url=image.get("href") if isinstance(image, dict) else None,
        duration=entry.get("itunes_duration"),
        guid=entry.get("id") or None,
    )


def parse_feed(data: bytes | str) -> Feed:
    parsed = feedparser.parse(data)
    if parsed.get("bozo") and not parsed.get("entries"):
        raise FeedError(f"Could not parse feed: {parsed.get('bozo_exception')}")
    return Feed(
        title=str(parsed.feed.get("title", "")).strip(),
        episodes=tuple(_episode(entry) for entry in parsed.entries),
    )


@dataclass(frozen=True)
class Fetched:
    """A feed download. `data` is None when the server said the feed hasn't changed (304)."""

    data: bytes | None
    etag: str | None = None
    last_modified: str | None = None


def _download(url: str, previous: Fetched | None) -> Fetched:
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"}
    if previous is not None:
        if previous.etag:
            headers["If-None-Match"] = previous.etag
        if previous.last_modified:
            headers["If-Modified-Since"] = previous.last_modified
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20.0) as response:
            data = response.read()
            encoding = response.headers.get("Content-Encoding", "").lower()
            etag = response.headers.get("ETag")
            last_modified = response.headers.get("Last-Modified")
    except urllib.error.HTTPError as exc:
        if exc.code == 304 and previous is not None:
            return Fetched(None, previous.etag, previous.last_modified)
        raise
    if encoding == "gzip":
        data = gzip.decompress(data)
    return Fetched(data, etag, last_modified)


async def fetch_url(url: str, previous: Fetched | None = None) -> Fetched:
    """Download a feed. Raises FeedError.

    Asks for gzip (feeds compress about 10x) and, given the previous download, sends its
    ETag / Last-Modified so an unchanged feed costs a body-less 304.

    This uses urllib rather than httpx: Patreon's Cloudflare challenges httpx's TLS handshake
    (which offers ALPN) with a 403 "Just a moment..." page, but lets urllib's through.
    """
    try:
        return await asyncio.to_thread(_download, url, previous)
    except (OSError, ValueError, EOFError, http.client.HTTPException, zlib.error) as exc:
        # URLError, HTTPError, timeouts, bad gzip, and a body cut short (IncompleteRead) or a
        # garbled response (BadStatusLine), which aren't OSErrors.
        raise FeedError(f"Could not fetch feed: {exc}") from exc


Fetch = Callable[[str, "Fetched | None"], Awaitable[Fetched]]


@dataclass
class _Cached:
    fetched_at: float
    feed: Feed
    download: Fetched  # validators for the next conditional request (body dropped)


class FeedClient:
    def __init__(
        self,
        fetch: Fetch = fetch_url,
        *,
        ttl: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetch = fetch
        self._ttl = ttl
        self._clock = clock
        self._cache: dict[str, _Cached] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def get(self, url: str) -> Feed:
        """Return the parsed feed, from cache if fresh. Raises FeedError.

        Once the cached copy is older than `ttl`, the feed is re-requested conditionally: if the
        server answers 304, the cached parse is reused without downloading or parsing again.
        """
        if not url:
            raise FeedError("Feed URL is not configured")
        lock = self._locks.setdefault(url, asyncio.Lock())
        async with lock:
            cached = self._cache.get(url)
            if cached and self._clock() - cached.fetched_at < self._ttl:
                return cached.feed
            fetched = await self._fetch(url, cached.download if cached else None)
            if fetched.data is None:
                if cached is None:
                    raise FeedError("Feed server sent 304 Not Modified without a cached copy")
                cached.fetched_at = self._clock()
                return cached.feed
            # feedparser is pure Python: a long feed can take a noticeable time to parse, which
            # would stall the bot's event loop (heartbeats, every other command) if done inline.
            feed = await asyncio.to_thread(parse_feed, fetched.data)
            validators = Fetched(None, fetched.etag, fetched.last_modified)
            self._cache[url] = _Cached(self._clock(), feed, validators)
            return feed


def make_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT}, timeout=20.0, follow_redirects=True
    )

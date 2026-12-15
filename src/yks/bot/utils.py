"""Small helpers shared by cogs."""

from __future__ import annotations

import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

import discord

FEED_UNAVAILABLE = "Couldn't reach the podcast feed right now. Try again in a bit."

_INTEGER = re.compile(r"-?[0-9]+")


def parse_int(text: str) -> int | None:
    """The whole number in `text`, or None. `str.isdigit()` isn't a safe check before `int()`: it
    accepts characters such as "²" that `int()` refuses."""
    text = text.strip()
    # 18 digits: more than any episode number or row id, and always fits in a BIGINT.
    return int(text) if _INTEGER.fullmatch(text) and len(text.lstrip("-")) <= 18 else None


def truncate(text: str, limit: int) -> str:
    """At most `limit` characters, ending in "..." if anything was cut."""
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def local_today(tz: ZoneInfo) -> date:
    return datetime.now(tz).date()


def find_emoji(guild: discord.Guild | None, name: str) -> discord.Emoji | None:
    """Find a guild emoji by name.

    Exact (case-insensitive) name first, then the first emoji whose name contains `name`.
    """
    if guild is None:
        return None
    wanted = name.lower()
    partial: discord.Emoji | None = None
    for emoji in guild.emojis:
        emoji_name = emoji.name.lower()
        if emoji_name == wanted:
            return emoji
        if partial is None and wanted in emoji_name:
            partial = emoji
    return partial

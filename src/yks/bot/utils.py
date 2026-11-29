"""Small helpers shared by cogs."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import discord


def local_today(tz: ZoneInfo) -> date:
    return datetime.now(tz).date()


def find_emoji(guild: discord.Guild | None, name: str) -> discord.Emoji | None:
    """Find a guild emoji by name, like Akairo's `resolveEmoji`.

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

"""Finding a stored clip's Discord message again (shared by `!clip` and /findtheclimp)."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

import discord

from yks.db.clips import mark_messages_deleted

if TYPE_CHECKING:
    from yks.bot.client import YKSBot
    from yks.db import Clip


async def fetch_clip_message(
    bot: YKSBot, clip: Clip, *, on_fetched: Callable[[], None] | None = None
) -> tuple[discord.Message, discord.Attachment] | None:
    """The clip's message and attachment, or None if it can't be found.

    A deleted message is marked deleted in the database. `on_fetched` runs once the fetch is
    over, whether it worked or not (for timings).
    """
    channel = bot.get_channel(clip.channel_id)
    if channel is None:
        return None
    try:
        message = await channel.fetch_message(clip.message_id)  # type: ignore[union-attr]
    except discord.NotFound:
        async with bot.db.session() as session:
            await mark_messages_deleted(session, [clip.message_id])
        return None
    finally:
        if on_fetched is not None:
            on_fetched()
    attachment = next((a for a in message.attachments if a.id == clip.attachment_id), None)
    return None if attachment is None else (message, attachment)

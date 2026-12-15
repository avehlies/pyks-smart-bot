from __future__ import annotations

import logging
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from yks.bot.checks import DefaultCooldown, GuildGate
from yks.bot.triggers import TriggerRegistry
from yks.config import Settings
from yks.db import Database
from yks.feeds import FeedClient, make_http_client

log = logging.getLogger(__name__)

# Cogs loaded at startup. Each phase adds its own.
EXTENSIONS: tuple[str, ...] = (
    "yks.bot.cogs.core",
    "yks.bot.cogs.triggers",
    "yks.bot.cogs.simple",
    "yks.bot.cogs.help",
    "yks.bot.cogs.welcome",
    "yks.bot.cogs.feeds",
    "yks.bot.cogs.tallies",
    "yks.bot.cogs.clips",
    "yks.bot.cogs.findtheclimp",
    "yks.bot.cogs.listen",
    "yks.bot.cogs.recipe_interceptor",
    "yks.bot.cogs.shorts",
)


def build_intents() -> discord.Intents:
    intents = discord.Intents.default()  # guilds, messages, reactions, voice states, ...
    intents.members = True  # welcome messages
    intents.message_content = True  # prefix commands and easter-egg regexes
    return intents


class YKSCommandTree(app_commands.CommandTree[Any]):
    """Slash commands and their autocomplete ignore blocked users, like prefix commands do."""

    async def interaction_check(self, interaction: discord.Interaction[Any], /) -> bool:
        return not self.client.is_blocked(interaction.user.id)


class YKSBot(commands.Bot):
    def __init__(self, settings: Settings, db: Database) -> None:
        super().__init__(
            command_prefix=commands.when_mentioned_or(settings.command_prefix),
            case_insensitive=True,
            intents=build_intents(),
            owner_id=settings.owner_id,
            help_command=None,  # replaced by the bot's own !help
            tree_cls=YKSCommandTree,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False),
        )
        self.settings = settings
        self.db = db
        self.guild_gate = GuildGate()
        self.triggers = TriggerRegistry()
        self.http_client = make_http_client()
        self.feeds = FeedClient()
        self.add_check(DefaultCooldown())
        self.add_check(self._not_blocked)

    async def _not_blocked(self, ctx: commands.Context[Any]) -> bool:
        return not self.is_blocked(ctx.author.id)

    def is_blocked(self, user_id: int) -> bool:
        """Is this one of the users the bot ignores completely (BLOCKED_USER_IDS)?"""
        return user_id in self.settings.blocked_user_ids

    def is_ignored(self, user: discord.abc.User) -> bool:
        """Should listeners skip this user: another bot, or a blocked user?"""
        return user.bot or self.is_blocked(user.id)

    async def setup_hook(self) -> None:
        for extension in EXTENSIONS:
            await self.load_extension(extension)
            log.info("Loaded extension %s", extension)

    async def close(self) -> None:
        await super().close()
        await self.http_client.aclose()

    async def on_ready(self) -> None:
        assert self.user is not None
        log.info("Logged in as %s (%s) in %d guild(s)", self.user, self.user.id, len(self.guilds))

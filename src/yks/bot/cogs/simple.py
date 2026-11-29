"""Registers the config-driven commands from `config/simple_commands.yaml`.

The file is read when the cog loads (at startup), so restart the bot to pick up edits.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from yks.bot.checks import DEFAULT_COOLDOWN_MS, akairo_cooldown
from yks.bot.simple_commands import SimpleCommand, load_simple_commands, run_simple_command
from yks.bot.triggers import Trigger

if TYPE_CHECKING:
    from yks.bot.client import YKSBot


async def _run(bot: YKSBot, spec: SimpleCommand, message: discord.Message) -> None:
    await run_simple_command(
        spec,
        message,
        gate=bot.guild_gate,
        assets_dir=bot.settings.assets_dir,
        tz=bot.settings.tz,
    )


def _build_command(bot: YKSBot, spec: SimpleCommand) -> commands.Command[Any, ..., Any]:
    async def callback(ctx: commands.Context[Any]) -> None:
        await _run(bot, spec, ctx.message)

    command: commands.Command[Any, ..., Any] = commands.Command(
        callback, name=spec.aliases[0], aliases=list(spec.aliases[1:]), hidden=True
    )
    if spec.cooldown_ms is not None:
        command = akairo_cooldown(spec.cooldown_ms, spec.rate)(command)
    return command


def _build_trigger(bot: YKSBot, spec: SimpleCommand) -> Trigger:
    assert spec.regex is not None

    async def handler(message: discord.Message) -> None:
        await _run(bot, spec, message)

    def mentions_bot(message: discord.Message) -> bool:
        return bot.user is not None and any(user.id == bot.user.id for user in message.mentions)

    return Trigger(
        name=f"simple:{spec.id}",
        pattern=spec.regex,
        handler=handler,
        cooldown_ms=spec.cooldown_ms if spec.cooldown_ms is not None else DEFAULT_COOLDOWN_MS,
        rate=spec.rate,
        condition=mentions_bot if spec.only_when_mentioned else None,
    )


class SimpleCommands(commands.Cog):
    def __init__(self, bot: YKSBot) -> None:
        self.bot = bot
        self._command_names: list[str] = []
        self._trigger_names: list[str] = []

    async def cog_load(self) -> None:
        for spec in load_simple_commands(self.bot.settings.simple_commands_file):
            if spec.aliases:
                command = _build_command(self.bot, spec)
                self.bot.add_command(command)
                self._command_names.append(command.name)
            else:
                trigger = _build_trigger(self.bot, spec)
                self.bot.triggers.add(trigger)
                self._trigger_names.append(trigger.name)

    async def cog_unload(self) -> None:
        for name in self._command_names:
            self.bot.remove_command(name)
        for name in self._trigger_names:
            self.bot.triggers.remove(name)


async def setup(bot: YKSBot) -> None:
    await bot.add_cog(SimpleCommands(bot))

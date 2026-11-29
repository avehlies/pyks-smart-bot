"""Config-driven commands (port of `commands/config/simpleCommands.ts`).

The commands themselves live in `config/simple_commands.yaml` (or the file `SIMPLE_COMMANDS_FILE`
points at); this module loads and validates that file and sends the responses.

Each entry is triggered either by `!alias` (a normal prefix command) or by a regex anywhere in a
message (an easter egg), and answers with a fixed response: text, an embed, an image, a guild
emoji, or a reaction on the triggering message. Cooldowns are per user; `guild_gate`
additionally limits the command to once per guild per window, whoever triggers it.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo

import discord
import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, model_validator

from yks.bot import utils
from yks.bot.checks import DAY, HOUR, MINUTE, GuildGate
from yks.config import DEFAULT_SIMPLE_COMMANDS_FILE


@dataclass(frozen=True)
class Text:
    content: str
    reply: bool = False


@dataclass(frozen=True)
class Embed:
    embed: dict[str, Any]


@dataclass(frozen=True)
class File:
    path: str  # relative to the assets directory
    name: str | None = None


@dataclass(frozen=True)
class RandomFile:
    items: tuple[File, ...]


@dataclass(frozen=True)
class RandomText:
    items: tuple[str, ...]
    reply: bool = False


@dataclass(frozen=True)
class RandomEmoji:
    names: tuple[str, ...]  # guild emoji names; sends one of those the guild has, or nothing


@dataclass(frozen=True)
class React:
    emoji: str  # guild emoji name to react to the message with; nothing if the guild lacks it


Response = Text | Embed | File | RandomFile | RandomText | RandomEmoji | React

# `{days_since:2021-04-07}` in a text response becomes the number of days since that date.
_DAYS_SINCE = re.compile(r"\{days_since:(\d{4}-\d{2}-\d{2})\}")


def render_text(content: str, today: date) -> str:
    return _DAYS_SINCE.sub(lambda m: str((today - date.fromisoformat(m[1])).days), content)


@dataclass(frozen=True)
class SimpleCommand:
    id: str
    response: Response
    aliases: tuple[str, ...] = ()
    regex: re.Pattern[str] | None = None
    cooldown_ms: int | None = None  # None: the 1 s default
    rate: int = 1
    guild_gate_ms: int | None = None
    skip_user_ids: frozenset[int] = field(default_factory=frozenset)
    # Regex triggers only: fire only when the message mentions the bot.
    only_when_mentioned: bool = False

    def __post_init__(self) -> None:
        if bool(self.aliases) == bool(self.regex):
            raise ValueError(f"{self.id}: needs exactly one of aliases or regex")
        if self.only_when_mentioned and not self.regex:
            raise ValueError(f"{self.id}: only_when_mentioned only works with regex")


# --- loading the YAML file -------------------------------------------------------------------

_UNITS_MS = {"ms": 1, "s": 1000, "m": MINUTE, "h": HOUR, "d": DAY}
_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)\s*$", re.IGNORECASE)


def _parse_duration(value: Any) -> Any:
    """`90s`, `1m`, `3h`, `1d` (or a bare number of milliseconds) -> milliseconds."""
    if value is None or isinstance(value, int):
        return value
    if isinstance(value, str) and (match := _DURATION.match(value)):
        return round(float(match[1]) * _UNITS_MS[match[2].lower()])
    raise ValueError(f"not a duration: {value!r} (use e.g. 30s, 1m, 3h, 1d)")


Duration = Annotated[int | None, BeforeValidator(_parse_duration)]


class _FileEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    name: str | None = None


def _file_entry(value: Any) -> Any:
    return {"path": value} if isinstance(value, str) else value


FileEntry = Annotated[_FileEntry, BeforeValidator(_file_entry)]


class _ResponseEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str | None = None
    random_text: list[str] | None = None
    embed: dict[str, Any] | None = None
    file: FileEntry | None = None
    random_file: list[FileEntry] | None = None
    random_emoji: list[str] | None = None
    react: str | None = None
    reply: bool = False

    @model_validator(mode="after")
    def _exactly_one(self) -> _ResponseEntry:
        kinds = [k for k in _RESPONSE_KINDS if getattr(self, k)]
        if len(kinds) != 1:
            raise ValueError(
                f"needs exactly one of {', '.join(_RESPONSE_KINDS)}"
                + (f" (got {', '.join(kinds)})" if kinds else "")
            )
        if self.reply and kinds[0] not in ("text", "random_text"):
            raise ValueError("reply only works with text or random_text")
        for text in [self.text or "", *(self.random_text or [])]:
            for day in _DAYS_SINCE.findall(text):
                date.fromisoformat(day)  # raises ValueError on a date like 2021-13-40
        return self

    def build(self) -> Response:
        if self.text is not None:
            return Text(self.text, reply=self.reply)
        if self.random_text:
            return RandomText(tuple(self.random_text), reply=self.reply)
        if self.embed:
            return Embed(self.embed)
        if self.file:
            return File(self.file.path, self.file.name)
        if self.random_file:
            return RandomFile(tuple(File(f.path, f.name) for f in self.random_file))
        if self.random_emoji:
            return RandomEmoji(tuple(self.random_emoji))
        assert self.react
        return React(self.react)


_RESPONSE_KINDS = ("text", "random_text", "embed", "file", "random_file", "random_emoji", "react")


class _CommandEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    aliases: list[str] = []
    regex: str | None = None
    cooldown: Duration = None
    rate: int = 1
    guild_gate: Duration = None
    skip_user_ids: list[int] = []
    only_when_mentioned: bool = False
    response: _ResponseEntry

    def build(self) -> SimpleCommand:
        return SimpleCommand(
            id=self.id,
            aliases=tuple(self.aliases),
            regex=re.compile(self.regex, re.IGNORECASE) if self.regex else None,
            cooldown_ms=self.cooldown,
            rate=self.rate,
            guild_gate_ms=self.guild_gate,
            skip_user_ids=frozenset(self.skip_user_ids),
            only_when_mentioned=self.only_when_mentioned,
            response=self.response.build(),
        )


class _CommandsFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    commands: list[_CommandEntry]


def parse_simple_commands(data: Any) -> tuple[SimpleCommand, ...]:
    """Validate already-parsed YAML and build the commands. Raises ValueError on a bad file."""
    commands = tuple(entry.build() for entry in _CommandsFile.model_validate(data).commands)
    seen_ids: set[str] = set()
    seen_aliases: set[str] = set()
    for spec in commands:
        if spec.id in seen_ids:
            raise ValueError(f"duplicate id: {spec.id}")
        seen_ids.add(spec.id)
        for alias in spec.aliases:
            if alias.lower() in seen_aliases:
                raise ValueError(f"{spec.id}: alias {alias!r} is already used")
            seen_aliases.add(alias.lower())
    return commands


def load_simple_commands(path: Path = DEFAULT_SIMPLE_COMMANDS_FILE) -> tuple[SimpleCommand, ...]:
    """Read and validate the commands file. Raises ValueError, naming the file, if it's invalid."""
    try:
        with path.open(encoding="utf-8") as f:
            return parse_simple_commands(yaml.safe_load(f))
    except (yaml.YAMLError, ValueError) as e:  # pydantic's ValidationError is a ValueError
        raise ValueError(f"{path}: {e}") from e


# --- responding ------------------------------------------------------------------------------


def _discord_file(item: File, assets_dir: Path) -> discord.File:
    path = assets_dir / item.path
    return discord.File(path, filename=item.name or path.name)


async def send_response(
    response: Response, message: discord.Message, *, assets_dir: Path, tz: ZoneInfo
) -> None:
    match response:
        case Text(content, reply):
            content = render_text(content, utils.local_today(tz))
            await (message.reply(content) if reply else message.channel.send(content))
        case Embed(embed):
            await message.channel.send(embed=discord.Embed.from_dict(embed))
        case File():
            await message.channel.send(file=_discord_file(response, assets_dir))
        case RandomFile(items):
            await message.channel.send(file=_discord_file(random.choice(items), assets_dir))
        case RandomText(items, reply):
            content = render_text(random.choice(items), utils.local_today(tz))
            await (message.reply(content) if reply else message.channel.send(content))
        case RandomEmoji(names):
            found = [e for name in names if (e := utils.find_emoji(message.guild, name))]
            if found:
                await message.channel.send(str(random.choice(found)))
        case React(name):
            if (emoji := utils.find_emoji(message.guild, name)) is not None:
                await message.add_reaction(emoji)


async def run_simple_command(
    spec: SimpleCommand,
    message: discord.Message,
    *,
    gate: GuildGate,
    assets_dir: Path,
    tz: ZoneInfo,
) -> bool:
    """Apply the command's guards, then respond. Returns True if a response was sent."""
    if message.author.id in spec.skip_user_ids:
        return False
    if message.guild is None:
        return False
    if spec.guild_gate_ms is not None and not gate.try_acquire(
        message.guild.id, spec.id, spec.guild_gate_ms
    ):
        return False
    await send_response(spec.response, message, assets_dir=assets_dir, tz=tz)
    return True

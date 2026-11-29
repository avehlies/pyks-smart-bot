"""Config-driven commands (port of `commands/config/simpleCommands.ts`).

The commands themselves live in `config/simple_commands.yaml` (or the file `SIMPLE_COMMANDS_FILE`
points at); this module loads and validates that file and sends the responses.

Each entry is triggered either by `!alias` (a normal prefix command) or by a regex anywhere in a
message (an easter egg), and answers with a fixed response. Cooldowns are per user; `guild_gate`
additionally limits the command to once per guild per window, whoever triggers it.
"""

from __future__ import annotations

import random
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

import discord
import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, model_validator

from yks.bot.checks import DAY, HOUR, MINUTE, GuildGate
from yks.bot.utils import bot_is_burgy_day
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


Response = Text | Embed | File | RandomFile | RandomText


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
    # Returns True when the cooldown should drop to the 1 s default (e.g. April 7 for !mug).
    relax_cooldown_when: Callable[[Any], bool] | None = None

    def __post_init__(self) -> None:
        if bool(self.aliases) == bool(self.regex):
            raise ValueError(f"{self.id}: needs exactly one of aliases or regex")


# --- loading the YAML file -------------------------------------------------------------------

# Conditions a command can name in `relax_cooldown_when`; add new ones here.
RELAX_CONDITIONS: dict[str, Callable[[Any], bool]] = {"burgy_day": bot_is_burgy_day}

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
    reply: bool = False

    @model_validator(mode="after")
    def _exactly_one(self) -> _ResponseEntry:
        kinds = [
            k for k in ("text", "random_text", "embed", "file", "random_file") if getattr(self, k)
        ]
        if len(kinds) != 1:
            raise ValueError(
                "needs exactly one of text, random_text, embed, file, random_file"
                + (f" (got {', '.join(kinds)})" if kinds else "")
            )
        if self.reply and kinds[0] not in ("text", "random_text"):
            raise ValueError("reply only works with text or random_text")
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
        assert self.random_file
        return RandomFile(tuple(File(f.path, f.name) for f in self.random_file))


class _CommandEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    aliases: list[str] = []
    regex: str | None = None
    cooldown: Duration = None
    rate: int = 1
    guild_gate: Duration = None
    skip_user_ids: list[int] = []
    relax_cooldown_when: Literal[tuple(RELAX_CONDITIONS)] | None = None  # type: ignore[valid-type]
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
            relax_cooldown_when=(
                RELAX_CONDITIONS[self.relax_cooldown_when] if self.relax_cooldown_when else None
            ),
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


async def send_response(response: Response, message: discord.Message, assets_dir: Path) -> None:
    match response:
        case Text(content, reply):
            await (message.reply(content) if reply else message.channel.send(content))
        case Embed(embed):
            await message.channel.send(embed=discord.Embed.from_dict(embed))
        case File():
            await message.channel.send(file=_discord_file(response, assets_dir))
        case RandomFile(items):
            await message.channel.send(file=_discord_file(random.choice(items), assets_dir))
        case RandomText(items, reply):
            content = random.choice(items)
            await (message.reply(content) if reply else message.channel.send(content))


async def run_simple_command(
    spec: SimpleCommand, message: discord.Message, *, gate: GuildGate, assets_dir: Path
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
    await send_response(spec.response, message, assets_dir)
    return True

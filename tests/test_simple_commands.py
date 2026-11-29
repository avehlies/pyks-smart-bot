from __future__ import annotations

from collections import Counter
from datetime import date
from pathlib import Path

import pytest

from yks.bot.checks import HOUR, MINUTE
from yks.bot.simple_commands import (
    File,
    RandomFile,
    Text,
    load_simple_commands,
    parse_simple_commands,
    render_text,
)
from yks.bot.utils import find_emoji
from yks.config import DEFAULT_ASSETS_DIR

from .fakes import FakeEmoji, FakeGuild

# Discord's upload limit for servers without boosts.
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

# The shipped config/simple_commands.yaml. Loading it checks that it is valid and that ids and
# aliases are unique.
SIMPLE_COMMANDS = load_simple_commands()


def _files() -> list[File]:
    out: list[File] = []
    for spec in SIMPLE_COMMANDS:
        if isinstance(spec.response, File):
            out.append(spec.response)
        elif isinstance(spec.response, RandomFile):
            out.extend(spec.response.items)
    return out


def test_ids_and_aliases_unique() -> None:
    ids = Counter(spec.id for spec in SIMPLE_COMMANDS)
    assert [i for i, n in ids.items() if n > 1] == []
    aliases = Counter(alias.lower() for spec in SIMPLE_COMMANDS for alias in spec.aliases)
    assert [a for a, n in aliases.items() if n > 1] == []


@pytest.mark.parametrize("item", _files(), ids=lambda f: f.path)
def test_asset_exists_and_is_uploadable(item: File) -> None:
    path = DEFAULT_ASSETS_DIR / item.path
    assert path.is_file()
    assert path.stat().st_size < MAX_UPLOAD_BYTES


def _parse(**entry: object) -> object:
    return parse_simple_commands({"commands": [{"id": "x", **entry}]})[0]


def test_parses_durations_and_responses() -> None:
    spec = _parse(
        aliases=["x"], cooldown="90s", guild_gate="3h", response={"text": "hi", "reply": True}
    )
    assert spec.cooldown_ms == 90_000  # type: ignore[attr-defined]
    assert spec.guild_gate_ms == 3 * HOUR  # type: ignore[attr-defined]
    assert spec.response == Text("hi", reply=True)  # type: ignore[attr-defined]
    spec = _parse(regex="^x$", cooldown=MINUTE, response={"file": {"path": "a.jpg", "name": "b"}})
    assert spec.regex.match("X")  # type: ignore[attr-defined]  # case-insensitive
    assert spec.cooldown_ms == MINUTE  # type: ignore[attr-defined]
    assert spec.response == File("a.jpg", "b")  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "entry",
    [
        {"aliases": ["x"], "response": {}},  # no response
        {"aliases": ["x"], "response": {"text": "a", "file": "b.jpg"}},  # two responses
        {"aliases": ["x"], "response": {"file": "b.jpg", "reply": True}},  # reply needs text
        {"aliases": ["x"], "regex": "x", "response": {"text": "a"}},  # both triggers
        {"response": {"text": "a"}},  # no trigger
        {"aliases": ["x"], "cooldown": "soon", "response": {"text": "a"}},  # bad duration
        {"aliases": ["x"], "typo": 1, "response": {"text": "a"}},  # unknown key
        {"aliases": ["x"], "response": {"text": "{days_since:2021-13-40}"}},  # bad date
        {"aliases": ["x"], "only_when_mentioned": True, "response": {"text": "a"}},  # regex only
        {"aliases": ["x"], "response": {"react": "e", "reply": True}},  # reply needs text
    ],
)
def test_rejects_bad_entries(entry: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        _parse(**entry)


def test_rejects_duplicate_aliases() -> None:
    entries = [
        {"id": "a", "aliases": ["same"], "response": {"text": "a"}},
        {"id": "b", "aliases": ["SAME"], "response": {"text": "b"}},
    ]
    with pytest.raises(ValueError, match="already used"):
        parse_simple_commands({"commands": entries})


def test_load_names_the_file(tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("commands: [{id: x, aliases: [x], response: {text: Who?}}]")
    with pytest.raises(ValueError, match=r"bad\.yaml"):
        load_simple_commands(path)


def test_days_since_placeholder() -> None:
    assert render_text("left {days_since:2021-04-07} days ago", date(2021, 4, 8)) == (
        "left 1 days ago"
    )
    assert render_text("no {placeholders} here", date(2021, 4, 8)) == "no {placeholders} here"


def test_find_emoji_prefers_exact_then_partial() -> None:
    guild = FakeGuild(emojis=[FakeEmoji("emma2"), FakeEmoji("Emma")])
    assert find_emoji(guild, "emma").name == "Emma"  # type: ignore[arg-type,union-attr]
    assert find_emoji(guild, "mma2").name == "emma2"  # type: ignore[arg-type,union-attr]
    assert find_emoji(guild, "nope") is None  # type: ignore[arg-type]
    assert find_emoji(None, "emma") is None

from __future__ import annotations

import pytest

from yks.bot.utils import parse_int, truncate


@pytest.mark.parametrize(
    ("text", "expected"),
    [("12", 12), (" 7 ", 7), ("-3", -3), ("", None), ("²", None), ("--5", None), ("9" * 25, None)],
)
def test_parse_int(text: str, expected: int | None) -> None:
    assert parse_int(text) == expected


def test_truncate() -> None:
    assert truncate("exactly10!", 10) == "exactly10!"
    assert truncate("eleven char", 10) == "eleven..."
    assert len(truncate("x" * 50, 10)) == 10

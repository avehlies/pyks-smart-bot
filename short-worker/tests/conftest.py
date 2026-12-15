"""Fixtures for the short worker's tests. The `youtube_shorts` table comes from the bot's
migrations (see the root conftest.py)."""

from __future__ import annotations

from collections.abc import AsyncIterator

import asyncpg
import pytest


@pytest.fixture
async def shorts_pool(migrated_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    pool = await asyncpg.create_pool(migrated_dsn, min_size=1, max_size=4)
    yield pool
    await pool.execute("TRUNCATE youtube_shorts")
    await pool.close()

"""Fixtures for the clip worker's tests. The `clips` table comes from the bot's migrations (see
the root conftest.py)."""

from __future__ import annotations

from collections.abc import AsyncIterator

import asyncpg
import pytest


@pytest.fixture
async def pool(migrated_dsn: str) -> AsyncIterator[asyncpg.Pool]:
    pool = await asyncpg.create_pool(migrated_dsn, min_size=1, max_size=4)
    yield pool
    await pool.execute("TRUNCATE clips RESTART IDENTITY")
    await pool.close()

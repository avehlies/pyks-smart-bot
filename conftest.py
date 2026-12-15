"""Fixtures for the worker apps' tests (the bot's are in tests/conftest.py)."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config


@pytest.fixture(scope="session")
def migrated_dsn() -> Iterator[str]:
    """A Postgres DSN for the disposable TEST_DATABASE_URL database, migrated to head: the
    workers' tables are the contract with the bot, so the schema comes from its migrations."""
    raw = os.environ.get("TEST_DATABASE_URL")
    if not raw:
        pytest.skip("TEST_DATABASE_URL not set")
    # Imported here so the bot's tests still run without the worker packages installed.
    from yks_worker_common.config import asyncpg_dsn

    dsn = asyncpg_dsn(raw)
    config = Config(str(Path(__file__).parent / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", dsn.replace("postgresql://", "postgresql+asyncpg://"))
    command.upgrade(config, "head")
    yield dsn

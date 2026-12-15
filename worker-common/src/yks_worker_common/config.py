"""Settings both workers share."""

from __future__ import annotations

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def asyncpg_dsn(url: str) -> str:
    """Accept the bot's SQLAlchemy URL (`postgresql+asyncpg://`) or a plain Postgres URL."""
    for prefix in ("postgresql+asyncpg://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql://" + url[len(prefix) :]
    return url


class BaseWorkerSettings(BaseSettings):
    """Each worker subclasses this and sets its own heartbeat defaults."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql://yks:yks@localhost:5432/yks"
    log_level: str = "INFO"

    # The worker touches this file every interval while it's healthy; the healthcheck fails when
    # it's older than the max age.
    heartbeat_file: str = "/tmp/yks-worker.heartbeat"
    heartbeat_interval_seconds: float = 60.0
    heartbeat_max_age_seconds: float = 300.0

    @field_validator("database_url")
    @classmethod
    def _dsn(cls, value: str) -> str:
        return asyncpg_dsn(value)

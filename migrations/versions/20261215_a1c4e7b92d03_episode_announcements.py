"""seen episodes and episode announcements

`seen_episodes` replaces the watcher's single stored title; `episode_announcements` is the queue
the watcher posts from.

Revision ID: a1c4e7b92d03
Revises: 3a9d7e1c5b42
Create Date: 2026-12-15 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a1c4e7b92d03"
down_revision: str | None = "3a9d7e1c5b42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "seen_episodes",
        sa.Column("feed", sa.String(length=16), nullable=False),
        sa.Column("episode_key", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("feed", "episode_key", name=op.f("pk_seen_episodes")),
    )
    op.create_table(
        "episode_announcements",
        sa.Column("feed", sa.String(length=16), nullable=False),
        sa.Column("episode_key", sa.Text(), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint(
            "feed", "episode_key", "guild_id", name=op.f("pk_episode_announcements")
        ),
    )


def downgrade() -> None:
    op.drop_table("episode_announcements")
    op.drop_table("seen_episodes")

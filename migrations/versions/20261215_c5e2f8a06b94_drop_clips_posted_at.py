"""drop clips.posted_at

The column was never used.

Revision ID: c5e2f8a06b94
Revises: a1c4e7b92d03
Create Date: 2026-12-15 12:05:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c5e2f8a06b94"
down_revision: str | None = "a1c4e7b92d03"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("clips", "posted_at")


def downgrade() -> None:
    op.add_column("clips", sa.Column("posted_at", sa.DateTime(timezone=True), nullable=True))

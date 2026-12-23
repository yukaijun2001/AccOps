"""add account password_changed_at column

Revision ID: d7f3c21e8a04
Revises: c4e8a91b3d20
Create Date: 2026-12-22 16:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d7f3c21e8a04"
down_revision: str | Sequence[str] | None = "c4e8a91b3d20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column("password_changed_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("accounts", "password_changed_at")

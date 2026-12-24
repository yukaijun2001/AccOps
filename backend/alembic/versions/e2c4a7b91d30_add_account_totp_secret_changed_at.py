"""add account totp_secret_changed_at column

Revision ID: e2c4a7b91d30
Revises: d7f3c21e8a04
Create Date: 2026-12-24 21:10:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e2c4a7b91d30"
down_revision: str | Sequence[str] | None = "d7f3c21e8a04"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column("totp_secret_changed_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("accounts", "totp_secret_changed_at")

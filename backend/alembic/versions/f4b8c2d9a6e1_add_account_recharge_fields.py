"""add account recharge probe fields

Revision ID: f4b8c2d9a6e1
Revises: a6f1c9d2e4b7
Create Date: 2026-12-29 16:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f4b8c2d9a6e1"
down_revision: str | Sequence[str] | None = "a6f1c9d2e4b7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column(
            "recharge_status",
            sa.String(length=16),
            nullable=False,
            server_default="",
        ),
    )
    op.add_column(
        "accounts",
        sa.Column(
            "recharge_message",
            sa.String(length=255),
            nullable=False,
            server_default="",
        ),
    )
    op.add_column(
        "accounts",
        sa.Column(
            "recharge_checked_at",
            sa.TIMESTAMP(timezone=True),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("accounts", "recharge_checked_at")
    op.drop_column("accounts", "recharge_message")
    op.drop_column("accounts", "recharge_status")

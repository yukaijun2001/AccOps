"""add account region columns

Revision ID: c4e8a91b3d20
Revises: 9d0f6a4b2c1e
Create Date: 2026-12-22 12:00:00.000000
"""

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa

from alembic import op

revision: str = "c4e8a91b3d20"
down_revision: str | Sequence[str] | None = "9d0f6a4b2c1e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column("region_code", sa.String(length=8), nullable=False, server_default=""),
    )
    op.add_column(
        "accounts",
        sa.Column("region_source", sa.String(length=16), nullable=False, server_default=""),
    )
    op.add_column(
        "accounts",
        sa.Column("region_profile_id", sa.String(length=64), nullable=False, server_default=""),
    )
    op.add_column(
        "accounts",
        sa.Column("region_verified_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )

    # 把已验证的历史 payment_profiles 地区回填到 accounts（兼容 PostgreSQL 与 SQLite）
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT account_id, country, payments_profile_id, verified_at, updated_at "
            "FROM payment_profiles "
            "WHERE status = 'verified' AND country IS NOT NULL AND country != ''"
        )
    ).fetchall()
    now = datetime.now(UTC)
    for row in rows:
        code = str(row[1] or "").strip().upper()
        if not code:
            continue
        profile_id = str(row[2] or "").strip()
        verified_at = row[3] or row[4] or now
        conn.execute(
            sa.text(
                "UPDATE accounts "
                "SET region_code = :code, "
                "    region_source = 'verified', "
                "    region_profile_id = :pid, "
                "    region_verified_at = :vat "
                "WHERE id = :aid AND (region_code IS NULL OR region_code = '')"
            ),
            {"code": code, "pid": profile_id, "vat": verified_at, "aid": row[0]},
        )


def downgrade() -> None:
    op.drop_column("accounts", "region_verified_at")
    op.drop_column("accounts", "region_profile_id")
    op.drop_column("accounts", "region_source")
    op.drop_column("accounts", "region_code")

"""unlimit browser concurrency

Revision ID: a6f1c9d2e4b7
Revises: e2c4a7b91d30
Create Date: 2026-12-25 19:58:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a6f1c9d2e4b7"
down_revision: str | Sequence[str] | None = "e2c4a7b91d30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 0 表示无上限。已经保存过 3/5/10 等旧限制的部署升级后也必须立即解除。
    op.execute(
        sa.text(
            "UPDATE config SET value = '0' WHERE key = 'max_concurrent_browsers'"
        )
    )


def downgrade() -> None:
    # 数据迁移无法可靠判断历史值，也不应把用户后来主动设置的 0 改回旧上限。
    pass

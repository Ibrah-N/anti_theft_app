"""add login_failures (login throttling)

Revision ID: d6f3b9a41e27
Revises: c4e8a1b72d95
Create Date: 2026-12-23 14:00:00.000000

Additive: one new small table, no change to existing data.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d6f3b9a41e27"
down_revision: str | None = "c4e8a1b72d95"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "login_failures",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("ip", sa.String(length=45), nullable=False),
        sa.Column(
            "occurred_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_login_failures_email_time", "login_failures", ["email", "occurred_at"])
    op.create_index("ix_login_failures_ip_time", "login_failures", ["ip", "occurred_at"])
    op.create_index(op.f("ix_login_failures_occurred_at"), "login_failures", ["occurred_at"])


def downgrade() -> None:
    op.drop_index(op.f("ix_login_failures_occurred_at"), table_name="login_failures")
    op.drop_index("ix_login_failures_ip_time", table_name="login_failures")
    op.drop_index("ix_login_failures_email_time", table_name="login_failures")
    op.drop_table("login_failures")

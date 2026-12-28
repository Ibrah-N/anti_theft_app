"""add crl_publications (signed revocation lists, step 1.6b)

Revision ID: e7a2c9d84f31
Revises: d6f3b9a41e27
Create Date: 2026-12-28 12:00:00.000000

Additive: one new table, no change to existing data. The lists in it are public (signed, no secrets).
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e7a2c9d84f31"
down_revision: str | None = "d6f3b9a41e27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "crl_publications",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("issuer_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("issuer_subject", sa.String(length=255), nullable=False),
        sa.Column("crl_number", sa.BigInteger(), nullable=False),
        sa.Column("this_update", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_update", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_count", sa.Integer(), nullable=False),
        sa.Column("pem", sa.Text(), nullable=False),
        sa.Column("uploaded_by_id", sa.Integer(), nullable=True),
        sa.Column(
            "uploaded_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.ForeignKeyConstraint(["uploaded_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("issuer_fingerprint", "crl_number", name="uq_crl_issuer_number"),
    )


def downgrade() -> None:
    op.drop_table("crl_publications")

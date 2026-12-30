"""device HTTP API with certificates (step 1.8): enrollment_requests; drop the per-vehicle device key

Revision ID: f8b4d1e6a259
Revises: e7a2c9d84f31
Create Date: 2026-12-29 12:00:00.000000

The camera/firmware no longer authenticates with a shared per-vehicle key; it uses its operating
certificate (docs/DEVICE-API.md). So the two columns that held the key's hash are removed. Nothing
else reads them. The downgrade puts the empty columns back (the keys themselves cannot come back).
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f8b4d1e6a259"
down_revision: str | None = "e7a2c9d84f31"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "enrollment_requests",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("device_id", sa.Integer(), nullable=False),
        sa.Column("birth_cert_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("public_key_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("csr_pem", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=20), server_default="pending", nullable=False),
        sa.Column("ip", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'superseded', 'issued')", name="ck_enrollment_requests_status"
        ),
        sa.ForeignKeyConstraint(["device_id"], ["devices.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_enrollment_requests_device_status", "enrollment_requests", ["device_id", "status"]
    )
    op.drop_column("vehicles", "device_key_created_at")
    op.drop_column("vehicles", "device_key_hash")


def downgrade() -> None:
    op.add_column("vehicles", sa.Column("device_key_hash", sa.String(length=64), nullable=True))
    op.add_column(
        "vehicles", sa.Column("device_key_created_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.drop_index("ix_enrollment_requests_device_status", table_name="enrollment_requests")
    op.drop_table("enrollment_requests")

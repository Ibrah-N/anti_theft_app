"""renewal and re-enrollment (step 1.10)

Revision ID: a3c5e7f91b24
Revises: f8b4d1e6a259
Create Date: 2027-01-02 12:00:00.000000

enrollment_requests gets a kind (enrollment or renewal), the signed certificate (public) and the time
it was issued. device_certificates gets the SHA-256 of the certificate's public key, so a renewal
that reuses an old key can be refused. Existing rows keep NULL there.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a3c5e7f91b24"
down_revision: str | None = "f8b4d1e6a259"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "enrollment_requests",
        sa.Column("kind", sa.String(length=12), server_default="enrollment", nullable=False),
    )
    op.add_column("enrollment_requests", sa.Column("certificate_pem", sa.Text(), nullable=True))
    op.add_column(
        "enrollment_requests", sa.Column("issued_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_check_constraint(
        "ck_enrollment_requests_kind", "enrollment_requests", "kind IN ('enrollment', 'renewal')"
    )
    op.add_column(
        "device_certificates", sa.Column("public_key_sha256", sa.String(length=64), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("device_certificates", "public_key_sha256")
    op.drop_constraint("ck_enrollment_requests_kind", "enrollment_requests", type_="check")
    op.drop_column("enrollment_requests", "issued_at")
    op.drop_column("enrollment_requests", "certificate_pem")
    op.drop_column("enrollment_requests", "kind")

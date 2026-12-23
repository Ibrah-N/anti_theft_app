"""add users.role and device_certificates.purpose

Revision ID: c4e8a1b72d95
Revises: b7d4f2a91c30
Create Date: 2026-12-23 00:00:00.000000

Phase 1, step 1.3. Additive:
  * users.role: every existing account becomes 'user' (the column default does it).
  * device_certificates.purpose: required, with no default on purpose. The table has no rows
    in any environment yet (certificates arrive with step 1.4). If a row ever existed, this
    migration would stop with a clear error instead of guessing a purpose.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c4e8a1b72d95'
down_revision: Union[str, None] = 'b7d4f2a91c30'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('role', sa.String(20), nullable=False, server_default='user'))
    op.create_check_constraint('ck_users_role', 'users', "role IN ('user', 'admin', 'factory')")

    op.add_column('device_certificates', sa.Column('purpose', sa.String(20), nullable=False))
    op.create_check_constraint(
        'ck_device_certificates_purpose', 'device_certificates', "purpose IN ('birth', 'operating')"
    )


def downgrade() -> None:
    op.drop_constraint('ck_device_certificates_purpose', 'device_certificates', type_='check')
    op.drop_column('device_certificates', 'purpose')
    op.drop_constraint('ck_users_role', 'users', type_='check')
    op.drop_column('users', 'role')

"""add device registry (devices, device_certificates) and the audit log

Revision ID: b7d4f2a91c30
Revises: a3c91e7d5b42
Create Date: 2026-12-22 00:00:00.000000

Phase 1, step 1.1. Purely additive: nothing existing is changed or dropped, and nothing reads
these tables yet, so the running app behaves exactly as before.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'b7d4f2a91c30'
down_revision: Union[str, None] = 'a3c91e7d5b42'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ── devices: one row per physical box ──────────────────────────────────
    op.create_table(
        'devices',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('serial', sa.String(100), nullable=False),
        sa.Column('hardware_revision', sa.String(50), nullable=True),
        sa.Column('status', sa.String(20), nullable=False, server_default='manufactured'),
        sa.Column('firmware_version', sa.String(50), nullable=True),
        sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('serial', name='uq_devices_serial'),
        sa.CheckConstraint(
            "status IN ('manufactured', 'unclaimed', 'active', 'stolen', 'retired')",
            name='ck_devices_status',
        ),
    )

    # ── device_certificates: certificates issued to devices (filled from step 1.4) ──
    op.create_table(
        'device_certificates',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('device_id', sa.Integer(), sa.ForeignKey('devices.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('cert_serial', sa.String(64), nullable=False),
        sa.Column('fingerprint_sha256', sa.String(64), nullable=False),
        sa.Column('not_before', sa.DateTime(timezone=True), nullable=False),
        sa.Column('not_after', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoke_reason', sa.String(200), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('fingerprint_sha256', name='uq_device_certificates_fingerprint'),
        sa.CheckConstraint('not_after > not_before', name='ck_device_certificates_validity'),
        sa.CheckConstraint("fingerprint_sha256 ~ '^[0-9a-f]{64}$'", name='ck_device_certificates_fingerprint'),
    )
    op.create_index('ix_device_certificates_device_id', 'device_certificates', ['device_id'])

    # ── audit_events: append-only log of security-relevant actions ─────────
    op.create_table(
        'audit_events',
        sa.Column('id', sa.BigInteger(), primary_key=True),
        sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('actor_type', sa.String(20), nullable=False),
        sa.Column('actor_id', sa.String(100), nullable=True),
        sa.Column('action', sa.String(100), nullable=False),
        sa.Column('target_type', sa.String(50), nullable=True),
        sa.Column('target_id', sa.String(100), nullable=True),
        sa.Column('ip', sa.String(45), nullable=True),
        sa.Column('details', postgresql.JSONB(), nullable=False, server_default='{}'),
        sa.CheckConstraint("actor_type IN ('user', 'device', 'system')", name='ck_audit_events_actor_type'),
    )
    op.create_index('ix_audit_events_occurred_at', 'audit_events', ['occurred_at'])
    op.create_index('ix_audit_events_target', 'audit_events', ['target_type', 'target_id'])

    # Append-only, enforced by the database itself: any UPDATE or DELETE is refused.
    op.execute("""
        CREATE FUNCTION audit_events_refuse_change() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'audit_events is append-only: % is not allowed', TG_OP;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE TRIGGER audit_events_append_only
        BEFORE UPDATE OR DELETE ON audit_events
        FOR EACH ROW EXECUTE FUNCTION audit_events_refuse_change()
    """)
    op.execute("""
        CREATE TRIGGER audit_events_no_truncate
        BEFORE TRUNCATE ON audit_events
        FOR EACH STATEMENT EXECUTE FUNCTION audit_events_refuse_change()
    """)

    # ── Backfill: every vehicle that already exists gets a device row ──────
    # The serial is the id the vehicle already uses in its MQTT topics (e.g. esp-001), so
    # nothing the device or app does changes. These are prototypes that are already in use.
    bind = op.get_bind()
    created = bind.execute(sa.text("""
        INSERT INTO devices (serial, hardware_revision, status)
        SELECT device_id, 'prototype', 'active' FROM vehicles ORDER BY id
        ON CONFLICT (serial) DO NOTHING
    """)).rowcount
    if created:
        bind.execute(
            sa.text("""
                INSERT INTO audit_events (actor_type, action, target_type, details)
                VALUES ('system', 'devices.backfilled', 'device', CAST(:details AS jsonb))
            """),
            {"details": '{"count": %d, "source": "vehicles.device_id"}' % created},
        )


def downgrade() -> None:
    # Drops the new tables only. The vehicles table and everything else is untouched.
    # (Dropping the table also drops its triggers; the function is a separate object.)
    op.drop_table('audit_events')
    op.execute("DROP FUNCTION IF EXISTS audit_events_refuse_change()")
    op.drop_table('device_certificates')
    op.drop_table('devices')

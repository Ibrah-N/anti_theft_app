"""Step 1.1 migration: existing vehicles get device rows, and the migration is reversible.

This test really runs Alembic against the test database: it steps back to the schema before
the registry existed, creates vehicles the way production had them, migrates forward, and
checks the result. It always finishes by putting the schema back to head and removing its data.
"""

from collections.abc import Iterator

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from alembic import command
from alembic.config import Config
from app.models.vehicle import Vehicle
from tests.conftest import _TEST_PASSWORD_HASH, BACKEND_DIR, test_engine

BEFORE = "a3c91e7d5b42"  # the revision just before the device registry


def _alembic() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return cfg


def _tables() -> set[str]:
    return set(inspect(test_engine).get_table_names())


@pytest.fixture
def old_schema() -> Iterator[Config]:
    """Schema as it was before 1.1; restored to head (and emptied) afterwards."""
    cfg = _alembic()
    command.downgrade(cfg, BEFORE)
    try:
        yield cfg
    finally:
        with Session(test_engine) as s:
            s.execute(text("DELETE FROM vehicles"))
            s.execute(text("DELETE FROM users"))
            s.commit()
        # Going down and up again also recreates audit_events, whose rows cannot be deleted.
        command.downgrade(cfg, BEFORE)
        command.upgrade(cfg, "head")


def _make_vehicles(*device_ids: str) -> None:
    with Session(test_engine) as s:
        # Raw SQL on purpose: this runs on the schema as it was at 1.1, before users.role existed,
        # so the current User model (which names that column) cannot be used here.
        owner_id = s.execute(
            text(
                "INSERT INTO users (email, full_name, hashed_password, is_active, is_verified, created_at) "
                "VALUES ('migration@example.com', 'Migration', :pw, true, false, now()) RETURNING id"
            ),
            {"pw": _TEST_PASSWORD_HASH},
        ).scalar_one()
        for n, device_id in enumerate(device_ids):
            s.add(
                Vehicle(
                    owner_id=owner_id,
                    name=f"Car {n}",
                    reg_number=f"MIG-{n}",
                    device_id=device_id,
                )
            )
        s.commit()


def test_old_schema_has_no_registry(old_schema):
    assert {"devices", "device_certificates", "audit_events"}.isdisjoint(_tables())


def test_existing_vehicles_become_active_prototype_devices(old_schema):
    _make_vehicles("esp-001", "esp-002", "AGS-000009")

    command.upgrade(old_schema, "head")

    with Session(test_engine) as s:
        rows = s.execute(
            text("SELECT serial, status, hardware_revision FROM devices ORDER BY serial")
        ).all()
        assert [tuple(r) for r in rows] == [
            ("AGS-000009", "active", "prototype"),
            ("esp-001", "active", "prototype"),
            ("esp-002", "active", "prototype"),
        ]
        # The vehicles themselves are untouched.
        assert s.execute(text("SELECT count(*) FROM vehicles")).scalar() == 3
        # One audit entry records the backfill.
        event = s.execute(
            text("SELECT actor_type, details FROM audit_events WHERE action = 'devices.backfilled'")
        ).one()
        assert event.actor_type == "system"
        assert event.details["count"] == 3


def test_migration_on_an_empty_database_adds_no_rows(old_schema):
    command.upgrade(old_schema, "head")
    with Session(test_engine) as s:
        assert s.execute(text("SELECT count(*) FROM devices")).scalar() == 0
        assert s.execute(text("SELECT count(*) FROM audit_events")).scalar() == 0


def test_downgrade_removes_only_the_new_tables(old_schema):
    _make_vehicles("esp-010")
    command.upgrade(old_schema, "head")
    assert {"devices", "device_certificates", "audit_events"} <= _tables()

    command.downgrade(old_schema, BEFORE)

    assert {"devices", "device_certificates", "audit_events"}.isdisjoint(_tables())
    with Session(test_engine) as s:
        assert s.execute(text("SELECT count(*) FROM vehicles")).scalar() == 1
        # The helper function is gone too: nothing is left behind.
        leftover = s.execute(
            text("SELECT count(*) FROM pg_proc WHERE proname = 'audit_events_refuse_change'")
        ).scalar()
        assert leftover == 0


def test_upgrade_downgrade_upgrade_is_repeatable(old_schema):
    _make_vehicles("esp-020")
    for _ in range(2):
        command.upgrade(old_schema, "head")
        command.downgrade(old_schema, BEFORE)
    command.upgrade(old_schema, "head")
    with Session(test_engine) as s:
        assert s.execute(text("SELECT serial FROM devices")).scalars().all() == ["esp-020"]

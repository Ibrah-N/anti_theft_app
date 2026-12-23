"""Step 1.3 migration: existing users become 'user', and a certificate without a purpose is never guessed."""

from collections.abc import Iterator

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from alembic import command
from alembic.config import Config
from tests.conftest import BACKEND_DIR, test_engine

BEFORE = "b7d4f2a91c30"  # the revision just before roles and certificate purposes
BEFORE_REGISTRY = "a3c91e7d5b42"


def _cfg() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return cfg


def _columns(table: str) -> set[str]:
    return {c["name"] for c in inspect(test_engine).get_columns(table)}


@pytest.fixture
def old_schema() -> Iterator[Config]:
    cfg = _cfg()
    command.downgrade(cfg, BEFORE)
    try:
        yield cfg
    finally:
        with Session(test_engine) as s:
            s.execute(text("DELETE FROM device_certificates"))
            s.execute(text("DELETE FROM devices"))
            s.execute(text("DELETE FROM users"))
            s.commit()
        command.downgrade(cfg, BEFORE_REGISTRY)  # also empties the append-only audit table
        command.upgrade(cfg, "head")


def _insert_user(email: str) -> None:
    with Session(test_engine) as s:
        s.execute(
            text(
                "INSERT INTO users (email, full_name, hashed_password, is_active, is_verified, created_at) "
                "VALUES (:e, 'Old User', 'x', true, true, now())"
            ),
            {"e": email},
        )
        s.commit()


def test_old_schema_has_neither_column(old_schema):
    assert "role" not in _columns("users")
    assert "purpose" not in _columns("device_certificates")


def test_existing_users_become_plain_users(old_schema):
    _insert_user("old1@example.com")
    _insert_user("old2@example.com")

    command.upgrade(old_schema, "head")

    with Session(test_engine) as s:
        roles = s.execute(text("SELECT role FROM users ORDER BY email")).scalars().all()
        assert roles == ["user", "user"]


def test_the_database_refuses_an_unknown_role(old_schema):
    command.upgrade(old_schema, "head")
    with Session(test_engine) as s, pytest.raises(DBAPIError):
        s.execute(text("UPDATE users SET role = 'root'"))
        s.execute(
            text(
                "INSERT INTO users (email, full_name, hashed_password, role) VALUES ('r@example.com', 'R', 'x', 'root')"
            )
        )
        s.flush()


def test_a_certificate_without_a_purpose_stops_the_migration(old_schema):
    """Never guess which kind an old certificate is: stop with an error instead."""
    with Session(test_engine) as s:
        s.execute(
            text("INSERT INTO devices (serial, status) VALUES ('STG-000001', 'manufactured')")
        )
        s.execute(
            text(
                "INSERT INTO device_certificates (device_id, cert_serial, fingerprint_sha256, not_before, not_after) "
                "SELECT id, '01', :fp, now(), now() + interval '1 day' FROM devices"
            ),
            {"fp": "ab" * 32},
        )
        s.commit()

    with pytest.raises(DBAPIError):
        command.upgrade(old_schema, "head")

    # The failed migration changed nothing: the schema is still the old one.
    assert "role" not in _columns("users")
    assert "purpose" not in _columns("device_certificates")


def test_downgrade_removes_both_columns(old_schema):
    command.upgrade(old_schema, "head")
    assert "role" in _columns("users") and "purpose" in _columns("device_certificates")
    command.downgrade(old_schema, BEFORE)
    assert "role" not in _columns("users") and "purpose" not in _columns("device_certificates")


def test_up_down_up_is_repeatable(old_schema):
    _insert_user("again@example.com")
    for _ in range(2):
        command.upgrade(old_schema, "head")
        command.downgrade(old_schema, BEFORE)
    command.upgrade(old_schema, "head")
    with Session(test_engine) as s:
        assert s.execute(text("SELECT role FROM users")).scalars().all() == ["user"]

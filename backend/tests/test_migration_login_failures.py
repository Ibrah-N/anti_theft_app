"""Step 1.3b migration: one new table, nothing else touched."""

from collections.abc import Iterator

import pytest
from sqlalchemy import inspect

from alembic import command
from alembic.config import Config
from tests.conftest import BACKEND_DIR, test_engine

BEFORE = "c4e8a1b72d95"


def _cfg() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return cfg


def _tables() -> set[str]:
    return set(inspect(test_engine).get_table_names())


@pytest.fixture
def old_schema() -> Iterator[Config]:
    cfg = _cfg()
    command.downgrade(cfg, BEFORE)
    try:
        yield cfg
    finally:
        command.upgrade(cfg, "head")


def test_the_table_comes_and_goes(old_schema):
    assert "login_failures" not in _tables()
    command.upgrade(old_schema, "head")
    assert "login_failures" in _tables()
    index_names = {i["name"] for i in inspect(test_engine).get_indexes("login_failures")}
    assert {"ix_login_failures_email_time", "ix_login_failures_ip_time"} <= index_names
    command.downgrade(old_schema, BEFORE)
    assert "login_failures" not in _tables()
    assert {"users", "devices", "audit_events"} <= _tables()


def test_up_down_up_is_repeatable(old_schema):
    for _ in range(2):
        command.upgrade(old_schema, "head")
        command.downgrade(old_schema, BEFORE)
    command.upgrade(old_schema, "head")
    assert "login_failures" in _tables()

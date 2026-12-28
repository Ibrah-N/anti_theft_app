"""Step 1.6b migration: one new table, nothing else touched."""

from collections.abc import Iterator

import pytest
from sqlalchemy import inspect

from alembic import command
from alembic.config import Config
from tests.conftest import BACKEND_DIR, test_engine

BEFORE = "d6f3b9a41e27"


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
    assert "crl_publications" not in _tables()
    command.upgrade(old_schema, "head")
    assert "crl_publications" in _tables()
    inspector = inspect(test_engine)
    columns = {c["name"] for c in inspector.get_columns("crl_publications")}
    assert {"issuer_fingerprint", "crl_number", "next_update", "pem", "uploaded_by_id"} <= columns
    unique = {
        u["name"]: u["column_names"] for u in inspector.get_unique_constraints("crl_publications")
    }
    assert unique == {"uq_crl_issuer_number": ["issuer_fingerprint", "crl_number"]}
    command.downgrade(old_schema, BEFORE)
    assert "crl_publications" not in _tables()
    assert {"users", "devices", "login_failures"} <= _tables()


def test_up_down_up_is_repeatable(old_schema):
    for _ in range(2):
        command.upgrade(old_schema, "head")
        command.downgrade(old_schema, BEFORE)
    command.upgrade(old_schema, "head")
    assert "crl_publications" in _tables()

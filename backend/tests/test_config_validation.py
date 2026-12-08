"""A wrong setting or an unready machine must stop the server at boot, with a clear message.

Part 1 checks the settings rules (app/core/config.py).
Part 2 checks the startup checks (app/core/startup_checks.py).
"""

import hashlib

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine

from app.core import config
from app.core.config import Settings, describe_errors, settings
from app.core.startup_checks import collect_problems, run_startup_checks

VALID = {
    "DATABASE_URL": "postgresql+psycopg2://user:pw@localhost:5433/db",
    "SECRET_KEY": "k" * 40,
    "MQTT_HOST": "localhost",
    "MQTT_USERNAME": "user",
    "MQTT_PASSWORD": "pw",
    "TURN_SECRET": "turn-secret-value",
}


def make_settings(**overrides) -> Settings:
    # _env_file=None: ignore any .env; the values given here are the only input.
    return Settings(_env_file=None, **{**VALID, **overrides})


def rejected_fields(**overrides) -> str:
    with pytest.raises(ValidationError) as excinfo:
        make_settings(**overrides)
    return describe_errors(excinfo.value)


# ── Part 1: settings rules ───────────────────────────────────────────────────
def test_valid_settings_are_accepted():
    assert make_settings().ALGORITHM == "HS256"


@pytest.mark.parametrize("key", ["", "short", "your_secret_key_here", "k" * 31])
def test_short_secret_key_is_rejected(key):
    assert "SECRET_KEY" in rejected_fields(SECRET_KEY=key)


def test_secret_key_of_minimum_length_is_accepted():
    assert make_settings(SECRET_KEY="k" * 32).SECRET_KEY == "k" * 32


@pytest.mark.parametrize("algorithm", ["none", "None", "", "RS256", "HS1"])
def test_unsafe_or_unknown_jwt_algorithm_is_rejected(algorithm):
    assert "ALGORITHM" in rejected_fields(ALGORITHM=algorithm)


@pytest.mark.parametrize("port", [0, -1, 65536, 99999])
def test_mqtt_port_out_of_range_is_rejected(port):
    assert "MQTT_PORT" in rejected_fields(MQTT_PORT=port)


@pytest.mark.parametrize("url", ["mysql://u:p@h/db", "sqlite:///x.db", "localhost"])
def test_non_postgres_database_url_is_rejected(url):
    assert "DATABASE_URL" in rejected_fields(DATABASE_URL=url)


@pytest.mark.parametrize("field", ["ACCESS_TOKEN_EXPIRE_MINUTES", "REFRESH_TOKEN_EXPIRE_DAYS"])
def test_token_lifetimes_must_be_positive(field):
    assert field in rejected_fields(**{field: 0})


def test_empty_turn_secret_is_rejected():
    assert "TURN_SECRET" in rejected_fields(TURN_SECRET="")


def test_secret_that_was_published_in_git_is_rejected(monkeypatch):
    leaked = "this-secret-was-once-committed-to-git-0123456789"
    monkeypatch.setattr(
        config, "KNOWN_COMPROMISED_SECRET_HASHES", {hashlib.sha256(leaked.encode()).hexdigest()}
    )
    assert "TURN_SECRET" in rejected_fields(TURN_SECRET=leaked)
    assert "SECRET_KEY" in rejected_fields(SECRET_KEY=leaked)


def test_every_problem_is_reported_at_once():
    report = rejected_fields(SECRET_KEY="short", MQTT_PORT=0, ALGORITHM="none")
    assert all(name in report for name in ("SECRET_KEY", "MQTT_PORT", "ALGORITHM"))


def test_error_report_never_contains_the_secret_value():
    assert "my-private-short-value" not in rejected_fields(SECRET_KEY="my-private-short-value")


# ── Part 2: startup checks ───────────────────────────────────────────────────
@pytest.fixture
def ready_settings(tmp_path) -> Settings:
    key_file = tmp_path / "firebase.json"
    key_file.write_text("{}")
    return settings.model_copy(
        update={"MEDIA_ROOT": str(tmp_path / "media"), "FIREBASE_CREDENTIALS": str(key_file)}
    )


def test_ready_machine_has_no_problems(ready_settings):
    assert collect_problems(ready_settings) == []
    run_startup_checks(ready_settings)  # must not raise


def test_missing_firebase_key_is_reported(ready_settings, tmp_path):
    cfg = ready_settings.model_copy(update={"FIREBASE_CREDENTIALS": str(tmp_path / "nope.json")})
    assert any("Firebase" in problem for problem in collect_problems(cfg))


def test_unusable_media_root_is_reported(ready_settings, tmp_path):
    a_file = tmp_path / "not-a-folder"
    a_file.write_text("x")
    cfg = ready_settings.model_copy(update={"MEDIA_ROOT": str(a_file)})
    assert any("MEDIA_ROOT" in problem for problem in collect_problems(cfg))


def test_unreachable_database_is_reported_without_leaking_the_password(ready_settings):
    dead = create_engine(
        "postgresql+psycopg2://someone:S3CRETPW@127.0.0.1:1/none",
        connect_args={"connect_timeout": 2},
    )
    problems = collect_problems(ready_settings, dead)
    assert any("database" in problem for problem in problems)
    assert "S3CRETPW" not in " ".join(problems)


def test_all_startup_problems_are_reported_together(ready_settings, tmp_path):
    cfg = ready_settings.model_copy(update={"FIREBASE_CREDENTIALS": str(tmp_path / "nope.json")})
    dead = create_engine(
        "postgresql+psycopg2://u:p@127.0.0.1:1/none", connect_args={"connect_timeout": 2}
    )
    with pytest.raises(RuntimeError) as excinfo:
        run_startup_checks(cfg, dead)
    message = str(excinfo.value)
    assert "Firebase" in message and "database" in message

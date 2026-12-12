"""The smoke-test script is code too: if an API change breaks it, CI should say so.

It is run here against the in-process app (no network). The live WebSocket step is not
included; it needs a real server.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

from app.core.config import settings
from app.models.user import User

_SPEC = importlib.util.spec_from_file_location(
    "smoke_test", Path(__file__).resolve().parent.parent / "scripts" / "smoke_test.py"
)
assert _SPEC and _SPEC.loader
smoke = importlib.util.module_from_spec(_SPEC)
sys.modules["smoke_test"] = smoke  # dataclasses look their own module up by name
_SPEC.loader.exec_module(smoke)


def _smoke_users(db) -> int:
    return db.query(User).filter(User.email.like("smoke-%@example.com")).count()


def test_full_run_passes_against_a_healthy_server(client):
    results = smoke.run_smoke(client, expect_env=settings.ENVIRONMENT)
    failures = [f"{r.name}: {r.detail}" for r in results if not r.ok]
    assert not failures
    assert len(results) >= 9  # every step actually ran


def test_wrong_environment_stops_before_creating_anything(client, db):
    other = "staging" if settings.ENVIRONMENT != "staging" else "development"
    results = smoke.run_smoke(client, expect_env=other)
    assert len(results) == 1 and not results[0].ok
    assert "Stopping before anything is created" in results[0].detail
    assert _smoke_users(db) == 0


def test_production_run_is_read_only(client, db, monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    results = smoke.run_smoke(client, expect_env="production")
    assert all(r.ok for r in results)
    assert _smoke_users(db) == 0


def test_a_missing_mqtt_connection_is_reported_when_required(client):
    results = smoke.run_smoke(client, expect_env=settings.ENVIRONMENT, require_mqtt=True)
    broker = next(r for r in results if r.name == "MQTT broker")
    assert not broker.ok  # tests run without the app's MQTT thread


def test_failed_login_stops_the_account_steps(client, monkeypatch):
    original_post = client.post

    # Break login for real: make every login attempt use a wrong password.
    def broken_post(url, *args, **kwargs):
        if url == "/api/auth/login":
            kwargs["json"] = {**kwargs["json"], "password": "definitely-wrong"}
        return original_post(url, *args, **kwargs)

    monkeypatch.setattr(client, "post", broken_post)
    results = smoke.run_smoke(client, expect_env=settings.ENVIRONMENT)
    names = [r.name for r in results]
    assert "login" in names and not next(r for r in results if r.name == "login").ok
    assert "token accepted" not in names  # nothing runs after a failed login


@pytest.mark.parametrize("flag", [True, False])
def test_main_exit_codes_follow_results(flag, monkeypatch):
    monkeypatch.setattr(smoke, "run_smoke", lambda *a, **k: [smoke.Result("x", flag)], raising=True)
    monkeypatch.setattr(
        "sys.argv", ["smoke_test.py", "http://localhost:9", "--expect-env", "development"]
    )
    monkeypatch.setattr(smoke, "_real_ws_check", lambda base: None)
    assert smoke.main() == (0 if flag else 1)

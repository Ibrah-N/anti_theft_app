"""ENVIRONMENT and PUSH_ENABLED: how staging is kept from touching production things."""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import main as app_main
from app.core.config import Settings, settings
from app.core.startup_checks import collect_problems
from app.models.device_token import DeviceToken
from app.models.user import User
from app.models.vehicle import Vehicle
from app.services import mqtt_handlers

BASE = {
    "DATABASE_URL": "postgresql+psycopg2://user:pw@localhost:5433/db",
    "SECRET_KEY": "k" * 40,
    "MQTT_HOST": "localhost",
    "MQTT_USERNAME": "user",
    "MQTT_PASSWORD": "pw",
    "TURN_SECRET": "turn-secret-value",
}


def make(**overrides) -> Settings:
    return Settings(_env_file=None, **{**BASE, **overrides})


def test_environment_defaults_to_development():
    assert make().ENVIRONMENT == "development"


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_shared_servers_refuse_debug_mode(environment):
    with pytest.raises(ValidationError, match="DEBUG must be False"):
        make(ENVIRONMENT=environment, DEBUG=True)
    assert make(ENVIRONMENT=environment, DEBUG=False).ENVIRONMENT == environment


def test_unknown_environment_name_is_rejected():
    with pytest.raises(ValidationError):
        make(ENVIRONMENT="prod")  # a typo must not silently become "not production"


def test_health_reports_the_environment():
    body = TestClient(app_main.app).get("/health").json()
    assert body["environment"] == settings.ENVIRONMENT


def test_firebase_key_is_not_required_when_push_is_disabled(tmp_path):
    cfg = settings.model_copy(
        update={
            "PUSH_ENABLED": False,
            "FIREBASE_CREDENTIALS": str(tmp_path / "missing.json"),
            "MEDIA_ROOT": str(tmp_path / "media"),
        }
    )
    assert not any("Firebase" in problem for problem in collect_problems(cfg))


def test_firebase_is_not_started_when_push_is_disabled(monkeypatch):
    monkeypatch.setattr(settings, "PUSH_ENABLED", False)

    def must_not_be_called(*args, **kwargs):
        raise AssertionError("Firebase was started although push is disabled")

    monkeypatch.setattr(app_main.firebase_admin, "get_app", must_not_be_called)
    app_main._init_firebase()


def test_no_push_is_sent_when_push_is_disabled(db, monkeypatch):
    user = User(email="push@example.com", phone="+10000000001", full_name="P", hashed_password="x")
    db.add(user)
    db.commit()
    vehicle = Vehicle(owner_id=user.id, name="V", reg_number="PUSH-1", device_id="PUSH-DEV")
    db.add(vehicle)
    db.add(DeviceToken(user_id=user.id, fcm_token="t" * 40))
    db.commit()

    sent = []
    monkeypatch.setattr(mqtt_handlers.messaging, "send", lambda message: sent.append(message))

    monkeypatch.setattr(settings, "PUSH_ENABLED", False)
    mqtt_handlers._send_push_notification(db, vehicle, "Title", "Body")
    assert sent == []

    monkeypatch.setattr(settings, "PUSH_ENABLED", True)
    mqtt_handlers._send_push_notification(db, vehicle, "Title", "Body")
    assert len(sent) == 1  # proves the test would notice a push if one were sent

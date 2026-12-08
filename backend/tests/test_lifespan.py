"""Startup and shutdown run through FastAPI's lifespan.

TestClient only runs them when used as a context manager (`with TestClient(...)`),
which is why every other test skips them. Here we run them with fakes in place of
Firebase, the MQTT broker and the cleanup thread.
"""

import threading

from fastapi.testclient import TestClient

from app import main as app_main
from app.services import mqtt_handlers


class FakeMqtt:
    def __init__(self) -> None:
        self.connected = threading.Event()
        self.disconnected = False
        self.callback = None
        self.is_connected = False

    def connect(self) -> None:
        self.connected.set()

    def disconnect(self) -> None:
        self.disconnected = True

    def set_db_callback(self, callback) -> None:
        self.callback = callback


def test_startup_and_shutdown_run_through_lifespan(monkeypatch):
    fake = FakeMqtt()
    calls: list[str] = []
    monkeypatch.setattr(app_main, "mqtt_service", fake)
    monkeypatch.setattr(app_main, "run_startup_checks", lambda: calls.append("checks"))
    monkeypatch.setattr(app_main, "_init_firebase", lambda: calls.append("firebase"))
    monkeypatch.setattr(app_main, "start_cleanup_thread", lambda: calls.append("cleanup"))
    monkeypatch.setattr(mqtt_handlers, "main_event_loop", None)  # restored after the test

    with TestClient(app_main.app) as client:
        assert client.get("/health").status_code == 200
        assert fake.connected.wait(timeout=2), "MQTT connect was never started"
        assert fake.callback is app_main.handle_mqtt_message
        assert mqtt_handlers.main_event_loop is not None
        assert calls == ["checks", "firebase", "cleanup"]  # checks come first
        assert not fake.disconnected  # still running while the server is up

    assert fake.disconnected  # shutdown ran when the server stopped

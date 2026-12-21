"""Error tracking: errors reach Sentry, and customer data never does.

The most important tests here build a small app, make it crash while handling a request full
of private data, and inspect the exact payload that would have been sent to Sentry.
"""

import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest
import sentry_sdk
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sentry_sdk.transport import Transport

from app.core import error_tracking
from app.core.config import Settings
from app.core.error_tracking import build_options, init_error_tracking, redact, scrub_event

BASE = {
    "DATABASE_URL": "postgresql+psycopg2://user:pw@localhost:5433/db",
    "SECRET_KEY": "k" * 40,
    "MQTT_HOST": "localhost",
    "MQTT_USERNAME": "user",
    "MQTT_PASSWORD": "pw",
    "TURN_SECRET": "turn-secret-value",
}
FAKE_DSN = "https://publickey@o0.ingest.sentry.io/0"


def make(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**BASE, **overrides})


class CapturingTransport(Transport):
    """Stands in for the network: keeps every event instead of sending it."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict[str, Any]] = []

    def capture_envelope(self, envelope: Any) -> None:
        event = envelope.get_event()
        if event is not None:
            self.events.append(event)


@pytest.fixture
def sentry() -> Iterator[CapturingTransport]:
    transport = CapturingTransport()
    assert init_error_tracking(
        make(SENTRY_DSN=FAKE_DSN, ENVIRONMENT="staging"), transport=transport
    )
    yield transport
    sentry_sdk.get_client().close(timeout=0)
    sentry_sdk.init()  # back to "off" so no other test is affected


def payload_text(transport: CapturingTransport) -> str:
    """Everything that would have been sent, as one string, for 'is X anywhere in it?'."""
    sentry_sdk.flush(timeout=2)
    return json.dumps(transport.events, default=str)


# ── Settings ──────────────────────────────────────────────────────────────────
def test_off_when_no_dsn():
    assert make().SENTRY_DSN == ""
    assert init_error_tracking(make()) is False


def test_dsn_must_be_https_or_empty():
    assert make(SENTRY_DSN=FAKE_DSN).SENTRY_DSN == FAKE_DSN
    assert make(SENTRY_DSN="  ").SENTRY_DSN == ""
    with pytest.raises(ValidationError, match="must be empty"):
        make(SENTRY_DSN="http://publickey@host/1")


def test_environment_name_is_sent_with_every_event(sentry):
    sentry_sdk.capture_message("hello")
    sentry_sdk.flush(timeout=2)
    assert sentry.events[0]["environment"] == "staging"


def test_privacy_options_are_switched_off():
    """Guards against someone 'tidying up' the options and re-enabling collection."""
    options = build_options(make(SENTRY_DSN=FAKE_DSN))
    collect = options["data_collection"]
    assert collect["user_info"] is False
    assert collect["cookies"] == {"mode": "off"}
    assert collect["http_headers"] == {"request": {"mode": "off"}}
    assert collect["http_bodies"] == []
    assert collect["url_query_params"] == {"mode": "off"}
    assert collect["stack_frame_variables"] is False
    assert collect["frame_context_lines"] == 0  # no lines of our source code
    assert options["traces_sample_rate"] is None
    assert options["max_breadcrumbs"] == 0


# ── Redaction of text ─────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("user ali.khan@example.com not found", "ali.khan@example.com"),
        ("bad token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl", "eyJhbGciOiJIUzI1NiJ9"),
        ("header was Authorization: Bearer abc123.def-456", "abc123.def-456"),
        ("connect postgresql://vigilx:s3cretPw@127.0.0.1/db failed", "s3cretPw"),
        ("key " + "ab12" * 16, "ab12" * 16),
        (
            "(psycopg2.errors.UniqueViolation) duplicate key\n[SQL: INSERT INTO users ...]\n"
            "[parameters: ('ali@example.com', '$2b$12$hashhashhash')]",
            "$2b$12$hashhashhash",
        ),
    ],
)
def test_redact_removes_private_values(text, secret):
    cleaned = redact(text)
    assert secret not in cleaned
    assert len(cleaned) > 5  # still a readable message, not an empty string


def test_redact_keeps_ordinary_messages():
    message = "Vehicle 42 has no GPS fix for 3 minutes"
    assert redact(message) == message


def test_scrub_event_removes_request_details_and_user():
    event = {
        "user": {"email": "a@b.com", "ip_address": "1.2.3.4"},
        "breadcrumbs": {"values": [{"message": "x"}]},
        "extra": {"anything": 1},
        "request": {
            "method": "POST",
            "url": "https://vigilx.duckdns.org/api/auth/login?token=abc",
            "headers": {"Authorization": "Bearer abc"},
            "cookies": {"s": "1"},
            "data": {"password": "hunter2"},
            "query_string": "token=abc",
        },
        "exception": {"values": [{"type": "ValueError", "value": "no user a@b.com"}]},
    }
    cleaned = scrub_event(event)
    assert "user" not in cleaned
    assert "breadcrumbs" not in cleaned
    assert "extra" not in cleaned
    assert cleaned["request"] == {
        "method": "POST",
        "url": "https://vigilx.duckdns.org/api/auth/login",
    }
    assert "a@b.com" not in json.dumps(cleaned)


def test_request_id_is_attached_for_matching_with_logs():
    token = error_tracking.request_id_var.set("req-123")
    try:
        assert scrub_event({})["tags"]["request_id"] == "req-123"
    finally:
        error_tracking.request_id_var.reset(token)
    assert "tags" not in scrub_event({})  # no request in progress: no tag


# ── End to end: what really leaves the server ─────────────────────────────────
def crashing_app() -> FastAPI:
    """Created AFTER Sentry starts, as in main.py, so Sentry can watch it."""
    app = FastAPI()

    @app.post("/boom")
    def boom(payload: dict[str, Any]):
        secret_local = "hunter2-LOCAL-VARIABLE"  # noqa: F841  (must never reach Sentry)
        raise ValueError(f"cannot process {payload['email']}")

    return app


def test_a_crash_is_reported_without_any_customer_data(sentry):
    client = TestClient(crashing_app(), raise_server_exceptions=False)
    client.cookies.set("session", "COOKIEVALUE000")
    response = client.post(
        "/boom?token=QUERYTOKEN123",
        json={"email": "ali.khan" + "@example.com", "password": "hunter2" + "-BODY"},
        headers={"Authorization": "Bearer HEADERTOKEN456", "X-Api-Key": "APIKEY789"},
    )
    assert response.status_code == 500

    text = payload_text(sentry)
    assert len(sentry.events) == 1
    event = sentry.events[0]
    assert event["exception"]["values"][0]["type"] == "ValueError"  # we DO learn what broke
    assert event["request"]["url"].endswith("/boom")  # ...and where

    for private in (
        "ali.khan",
        "hunter2-BODY",
        "hunter2-LOCAL-VARIABLE",
        "QUERYTOKEN123",
        "HEADERTOKEN456",
        "APIKEY789",
        "COOKIEVALUE000",
    ):
        assert private not in text, f"{private} would have been sent to Sentry"


def test_logger_error_becomes_an_issue_but_info_does_not(sentry):
    log = logging.getLogger("tests.error_tracking")
    log.info("routine message for user ali@example.com")
    log.error("push failed for ali@example.com")
    text = payload_text(sentry)
    assert len(sentry.events) == 1
    assert "push failed" in text
    assert "ali@example.com" not in text
    assert "routine message" not in text


def test_normal_network_noise_is_not_reported(sentry):
    from starlette.websockets import WebSocketDisconnect

    sentry_sdk.capture_exception(WebSocketDisconnect())
    sentry_sdk.capture_exception(ConnectionResetError())
    sentry_sdk.flush(timeout=2)
    assert sentry.events == []

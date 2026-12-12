"""Request IDs and structured logging.

Uses a tiny app of its own, so only the middleware is under test.
"""

import json
import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.logging_config import JsonFormatter, install_request_id_factory, request_id_var
from app.core.middleware import RequestContextMiddleware

install_request_id_factory()  # idempotent; main.py already did this in a real run


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)

    @app.get("/ping")
    def ping():  # a plain `def` route runs in a worker thread: the ID must follow it there
        logging.getLogger("test.handler").info("inside handler")
        return {"ok": True}

    @app.get("/boom")
    def boom():
        raise RuntimeError("kaboom")

    return TestClient(app, raise_server_exceptions=False)


def _records(caplog, logger_name: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == logger_name]


def _request_line(caplog) -> logging.LogRecord:
    """The one 'request' summary line (not an error record from the same logger)."""
    return next(r for r in _records(caplog, "app.request") if r.getMessage() == "request")


def test_every_response_carries_a_fresh_request_id(client):
    first = client.get("/ping").headers["X-Request-ID"]
    second = client.get("/ping").headers["X-Request-ID"]
    assert len(first) == 32 and first != second


def test_safe_id_from_caller_is_kept_and_reaches_log_lines(client, caplog):
    caplog.set_level(logging.INFO)
    response = client.get("/ping", headers={"X-Request-ID": "app-req-123"})
    assert response.headers["X-Request-ID"] == "app-req-123"
    assert _records(caplog, "test.handler")[0].request_id == "app-req-123"
    assert _request_line(caplog).request_id == "app-req-123"


@pytest.mark.parametrize("bad_id", ["has spaces in it", "x" * 65, "semi;colon", 'quote"'])
def test_unsafe_id_is_replaced(client, bad_id):
    sent = client.get("/ping", headers={"X-Request-ID": bad_id}).headers["X-Request-ID"]
    assert sent != bad_id and len(sent) == 32


def test_request_line_has_method_path_status_duration(client, caplog):
    caplog.set_level(logging.INFO)
    client.get("/ping")
    record = _request_line(caplog)
    assert (record.method, record.path, record.status) == ("GET", "/ping", 200)
    assert record.duration_ms >= 0


def test_query_string_is_never_logged(client, caplog):
    caplog.set_level(logging.DEBUG)
    client.get("/ping?token=SUPER-SECRET-TOKEN")
    # Only the server's own loggers: the test client (httpx) prints the URLs it requests.
    server_records = [r for r in caplog.records if r.name.startswith(("app", "test"))]
    assert server_records, "expected the server to log something"
    for record in server_records:
        assert "SUPER-SECRET-TOKEN" not in json.dumps(record.__dict__, default=str)


def test_crash_returns_500_and_is_logged_with_traceback_and_id(client, caplog):
    caplog.set_level(logging.INFO)
    response = client.get("/boom")
    assert response.status_code == 500
    error = next(r for r in caplog.records if r.levelno == logging.ERROR)
    assert error.exc_info and error.request_id != "-"
    assert _request_line(caplog).status == 500


def test_request_id_is_cleared_after_the_request(client):
    client.get("/ping")
    assert request_id_var.get() == "-"


def test_json_formatter_output():
    lines: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(JsonFormatter().format(record))

    logger = logging.getLogger("fmt.test")
    logger.addHandler(Capture())
    logger.propagate = False
    logger.setLevel(logging.INFO)
    token = request_id_var.set("abc123")
    try:
        logger.info("héllo %s", "world", extra={"vehicle_id": 7})
        try:
            raise ValueError("bad")
        except ValueError:
            logger.exception("failed")
    finally:
        request_id_var.reset(token)

    ok, failed = (json.loads(line) for line in lines)
    assert ok["message"] == "héllo world"
    assert ok["request_id"] == "abc123" and ok["vehicle_id"] == 7 and ok["level"] == "INFO"
    assert "ValueError: bad" in failed["exception"]


def test_uvicorn_colour_duplicate_is_not_added_to_json():
    record = logging.LogRecord("uvicorn.error", logging.INFO, "f", 1, "Started %d", (1,), None)
    record.color_message = "Started \x1b[36m%d\x1b[0m"
    assert "color_message" not in json.loads(JsonFormatter().format(record))

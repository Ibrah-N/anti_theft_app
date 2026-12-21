"""Error tracking with Sentry: you hear about a crash before a customer writes to you.

What it does
    Every unhandled error (HTTP 500, a crash in the MQTT thread) and every
    `logger.error(...)` / `logger.exception(...)` becomes one "issue" in Sentry, with the
    stack trace, the environment (staging / production) and the request ID that also
    appears in our JSON logs. Repeated errors are grouped into one issue.

What it must NEVER send (customers trust us with their vehicle's location)
    No emails, passwords, tokens, cookies, request bodies, query strings, headers or the
    values of local variables. Two layers enforce this:
      1. `data_collection` below switches every automatic category off. (Sentry SDK 3.x
         collects most of them by default, so each one is set explicitly.)
      2. `scrub_event` runs on every event right before it leaves this server and
         removes whatever slipped through, including emails and tokens that ended up
         inside an error message. tests/test_error_tracking.py checks the real payload.

Turned off unless SENTRY_DSN is set, so laptops and tests never send anything.

Check that it works end to end (sends one harmless test error to Sentry):
    venv/bin/python -m app.core.error_tracking
"""

import logging
import os
import re
import sys
from typing import Any

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.transport import Transport
from starlette.websockets import WebSocketDisconnect

from app.core.config import Settings, settings
from app.core.logging_config import request_id_var

logger = logging.getLogger(__name__)

# Normal network noise, not bugs: a phone going into a tunnel, a client closing the app.
_IGNORED_ERRORS: list[type[BaseException]] = [
    WebSocketDisconnect,
    ConnectionResetError,
    BrokenPipeError,
]

# ── Redaction of free text (error messages) ──────────────────────────────────
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # SQLAlchemy appends "[parameters: (...)]" = the real values of the failed query
    (re.compile(r"\[parameters:.*", re.DOTALL), "[parameters removed]"),
    (re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]*"), "[jwt]"),  # JSON web tokens
    (re.compile(r"(?i)bearer\s+[\w.~+/=-]+"), "bearer [token]"),
    (re.compile(r"(://[^:/\s@]+):[^@/\s]+@"), r"\1:[password]@"),  # user:password@host
    (re.compile(r"[\w.%+-]+@[\w-]+(?:\.[\w-]+)+"), "[email]"),
    (re.compile(r"\b[0-9a-fA-F]{32,}\b"), "[secret]"),  # long hex = keys, secrets
]


def redact(text: str) -> str:
    """Remove emails, tokens, passwords and query values from a piece of text."""
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _redact_deep(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: _redact_deep(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_deep(v) for v in value]
    return value


def scrub_event(event: Any, hint: Any = None) -> Any:
    """Runs on every event just before it is sent. Returns the cleaned event."""
    # Who: never. We do not tell Sentry which customer hit the error.
    event.pop("user", None)
    event.pop("breadcrumbs", None)  # the trail of what happened before; could hold anything
    event.pop("extra", None)  # free-form data from log calls

    # What the customer sent: keep only "which endpoint", not what was in it.
    request = event.get("request")
    if isinstance(request, dict):
        url = str(request.get("url", "")).split("?", 1)[0]
        event["request"] = {"method": request.get("method"), "url": url}

    # Error texts can contain a customer's email or a token. Redact them.
    for value in (event.get("exception") or {}).get("values", []) or []:
        if isinstance(value.get("value"), str):
            value["value"] = redact(value["value"])
    if isinstance(event.get("message"), str):
        event["message"] = redact(event["message"])
    if isinstance(event.get("logentry"), dict):
        event["logentry"] = _redact_deep(event["logentry"])

    # Same ID as in our JSON logs, so one search finds both:  request_id:"3f2a..."
    request_id = request_id_var.get()
    if request_id != "-":
        event.setdefault("tags", {})["request_id"] = request_id
    return event


def build_options(cfg: Settings) -> dict[str, Any]:
    """The Sentry settings, as plain data (so a test can look at them)."""
    return {
        "dsn": cfg.SENTRY_DSN,
        "environment": cfg.ENVIRONMENT,  # staging and production errors are never mixed up
        "before_send": scrub_event,
        "ignore_errors": list(_IGNORED_ERRORS),
        "traces_sample_rate": None,  # errors only: no performance tracing
        "max_breadcrumbs": 0,
        # Switch every automatic data category off. Anything not listed here is
        # collected by default in SDK 3.x.
        "data_collection": {
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_headers": {"request": {"mode": "off"}},
            "http_bodies": [],
            "url_query_params": {"mode": "off"},
            "database_query_data": False,
            "queues": False,
            "stack_frame_variables": False,  # values of local variables
            # Sentry would also send ~5 lines of OUR SOURCE CODE around each crash. A
            # hard-coded secret or sample email in those lines would leak (the old TURN
            # secret was exactly that). File, function and line number are still sent,
            # and the repository is where to read the code.
            "frame_context_lines": 0,
        },
        "integrations": [
            # logger.error()/logger.exception() become Sentry issues; nothing else
            # from the logs is sent (no "logs", no breadcrumbs).
            LoggingIntegration(level=None, event_level=logging.ERROR, breadcrumb_level=None),
        ],
    }


def init_error_tracking(cfg: Settings = settings, *, transport: Transport | None = None) -> bool:
    """Start Sentry if SENTRY_DSN is set. Returns True when it is on.

    Call once, early, before the FastAPI app is created. `transport` is only for tests
    (it captures events instead of sending them).
    """
    if not cfg.SENTRY_DSN:
        logger.info("Error tracking is off (SENTRY_DSN is not set)")
        return False
    os.environ.setdefault(
        "SENTRY_AGENT_HINTS", "0"
    )  # the SDK's setup tips would repeat in every log
    options = build_options(cfg)
    if transport is not None:
        options["transport"] = transport
    sentry_sdk.init(**options)
    logger.info("Error tracking is on (environment=%s)", cfg.ENVIRONMENT)  # never log the DSN
    return True


def main() -> int:
    """`python -m app.core.error_tracking`: send one test error and report what happened."""
    if not init_error_tracking():
        print("SENTRY_DSN is not set in this environment, nothing was sent.")
        return 1
    try:
        raise RuntimeError(f"Sentry test error from {settings.ENVIRONMENT} (safe to ignore)")
    except RuntimeError:
        sentry_sdk.capture_exception()
    sentry_sdk.flush(timeout=10)  # wait until the event has left this machine
    print("Test error sent. It should appear in Sentry within a minute.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

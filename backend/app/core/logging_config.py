"""Structured logging: one JSON object per line, each tagged with its request ID.

Why: plain text lines are hard to search. With JSON you can filter on any field, e.g.
    journalctl -u vigilx -o cat | jq 'select(.request_id == "3f2a...")'
shows everything that happened while serving ONE request.
"""

import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime

# Holds the ID of the request being handled. A ContextVar (not a global) keeps each
# request's value separate even when many requests run at the same time.
request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

PLAIN_FORMAT = "%(asctime)s %(levelname)s %(name)s [%(request_id)s] — %(message)s"

# Attributes every LogRecord has. Anything else came from `extra={...}` in a log call.
# "color_message" is uvicorn's copy of its messages with terminal colour codes in them: noise in JSON.
_STANDARD_ATTRS = set(logging.makeLogRecord({}).__dict__) | {
    "message",
    "asctime",
    "request_id",
    "color_message",
}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", "-"),
        }
        # logger.info("x", extra={"vehicle_id": 7}) -> {"vehicle_id": 7} in the JSON.
        for key, value in record.__dict__.items():
            if key not in _STANDARD_ATTRS and not key.startswith("_"):
                entry.setdefault(key, value)
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


_factory_installed = False


def install_request_id_factory() -> None:
    """Stamp the current request ID on every log record, whichever handler prints it."""
    global _factory_installed
    if _factory_installed:
        return
    previous = logging.getLogRecordFactory()

    def factory(*args, **kwargs) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        record.request_id = request_id_var.get()
        return record

    logging.setLogRecordFactory(factory)
    _factory_installed = True


def setup_logging(*, json_output: bool, level: int = logging.INFO) -> None:
    install_request_id_factory()

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if json_output else logging.Formatter(PLAIN_FORMAT))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)

    # uvicorn's own messages go through the same handler, so they are JSON too.
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True

    # uvicorn's access log prints the full URL, including ?token=<login token> on
    # WebSocket connections. RequestContextMiddleware logs each request instead,
    # with the path only.
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False
    access.disabled = True

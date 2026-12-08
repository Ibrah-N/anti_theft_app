"""Gives every request an ID and writes one log line per request.

The ID comes from the caller's X-Request-ID header when it is safe, otherwise we make
one. It is returned in the response header, so a user (or the app) can quote it in a
bug report and we can find every log line for that request.

Written as a plain ASGI middleware (not Starlette's BaseHTTPMiddleware) so the request
ID reliably reaches code that runs in worker threads, and WebSockets pass straight through.
"""

import logging
import re
import time
import uuid

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging_config import request_id_var

REQUEST_ID_HEADER = "X-Request-ID"

# Only accept IDs that are short and boring. Anything else could be used to forge log lines.
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# Monitors call these every few seconds; logging each at INFO would bury real traffic.
_QUIET_PATHS = {"/", "/health"}

logger = logging.getLogger("app.request")


def _request_id_from(scope: Scope) -> str:
    wanted = REQUEST_ID_HEADER.lower().encode()
    for name, value in scope["headers"]:
        if name == wanted:
            candidate = value.decode("latin-1")
            if _SAFE_ID.match(candidate):
                return candidate
    return uuid.uuid4().hex


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        request_id = _request_id_from(scope)
        token = request_id_var.set(request_id)
        try:
            if scope["type"] == "websocket":
                await self.app(scope, receive, send)
            else:
                await self._handle_http(scope, receive, send, request_id)
        finally:
            request_id_var.reset(token)

    async def _handle_http(
        self, scope: Scope, receive: Receive, send: Send, request_id: str
    ) -> None:
        status = 500  # stays 500 if the app crashes before sending a response
        started = time.perf_counter()

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message).append(REQUEST_ID_HEADER, request_id)
            await send(message)

        # Path only, NEVER the query string: it can hold secrets (WebSocket ?token=...).
        fields = {"method": scope["method"], "path": scope["path"]}
        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            logger.exception("Unhandled error", extra=fields)
            raise
        finally:
            level = logging.DEBUG if scope["path"] in _QUIET_PATHS else logging.INFO
            duration_ms = round((time.perf_counter() - started) * 1000, 1)
            logger.log(
                level, "request", extra={**fields, "status": status, "duration_ms": duration_ms}
            )

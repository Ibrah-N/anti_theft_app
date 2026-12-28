import asyncio
import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import firebase_admin
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from firebase_admin import credentials

from app import models  # noqa: F401  (registers every model with SQLAlchemy before first use)
from app.core.config import settings
from app.core.error_tracking import init_error_tracking
from app.core.logging_config import setup_logging
from app.core.middleware import RequestContextMiddleware
from app.core.startup_checks import run_startup_checks

# Import routers
from app.routes import admin, alerts, auth, crl, device, factory, gps, vehicle, ws
from app.services import board_gate, mqtt_handlers
from app.services.media_cleanup import start_cleanup_thread
from app.services.mqtt_handlers import handle_mqtt_message
from app.services.mqtt_service import mqtt_service

# JSON lines in production, readable text while DEBUG=True on a developer machine.
setup_logging(json_output=not settings.DEBUG)
logger = logging.getLogger(__name__)

# Before the app object exists, so Sentry can watch it from the first request.
# Does nothing unless SENTRY_DSN is set.
init_error_tracking()


# ── Startup / shutdown ────────────────────────────────────────────────────────
"""Everything before `yield` runs once at startup, everything after it at shutdown."""


def _init_firebase() -> None:
    if not settings.PUSH_ENABLED:
        logger.info("Push notifications are disabled (PUSH_ENABLED=False): Firebase not started")
        return
    try:
        firebase_admin.get_app()  # already initialised (e.g. the app started twice in a test)
    except ValueError:
        firebase_admin.initialize_app(credentials.Certificate(settings.FIREBASE_CREDENTIALS))
        logger.info("Firebase Admin initialized")


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Everything before `yield` runs once at startup, everything after it at shutdown."""
    run_startup_checks()  # refuse to start (with a clear message) if the environment is wrong
    _init_firebase()

    # The MQTT thread cannot await, so it needs the server's event loop to hand
    # incoming messages over to the WebSocket code.
    mqtt_handlers.main_event_loop = asyncio.get_running_loop()

    # Register the message handler BEFORE connecting, so no early message is dropped.
    mqtt_service.set_db_callback(handle_mqtt_message)
    threading.Thread(target=mqtt_service.connect, daemon=True).start()
    logger.info("MQTT service starting in background thread")

    start_cleanup_thread()

    yield  # ← the server handles requests while we are paused here

    mqtt_service.disconnect()
    logger.info("MQTT service stopped")


# ── App instance ──────────────────────────────────────────────────────────────
app = FastAPI(
    title=settings.APP_NAME,
    description="Anti-theft vehicle security system API",
    version="1.0.0",
    debug=settings.DEBUG,
    lifespan=lifespan,
)

# ── CORS — allows Flutter app to talk to this API ────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # tighten this in production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Added after CORS so it is the outermost layer: the request ID covers everything.
app.add_middleware(RequestContextMiddleware)


# ── Routers ───────────────────────────────────────────────────────────────────
@app.exception_handler(board_gate.BoardNotAllowed)
async def _board_not_allowed(_request: Request, _exc: board_gate.BoardNotAllowed):
    """A command for a board that is blocked, retired or unknown: say so, send nothing."""
    return JSONResponse(status_code=409, content={"detail": "This device is not available"})


app.include_router(auth.router, prefix="/api/auth", tags=["Auth"])
app.include_router(vehicle.router, prefix="/api/vehicle", tags=["Vehicle"])
app.include_router(alerts.router, prefix="/api/alerts", tags=["Alerts"])
app.include_router(gps.router, prefix="/api/gps", tags=["GPS"])
app.include_router(device.router, prefix="/api/device", tags=["Device"])
app.include_router(factory.router, prefix="/api/factory", tags=["Factory"])
app.include_router(admin.router, prefix="/api/admin", tags=["Admin"])
app.include_router(crl.router, prefix="/api/crl", tags=["Revocation"])
app.include_router(ws.router, tags=["WebSocket"])


# ── Health check ──────────────────────────────────────────────────────────────
@app.get("/", tags=["Health"])
def root():
    return {"status": "online", "app": settings.APP_NAME}


@app.get("/health", tags=["Health"])
def health():
    return {
        "status": "online",
        "app": settings.APP_NAME,
        "environment": settings.ENVIRONMENT,
        "mqtt_connected": mqtt_service.is_connected,
    }

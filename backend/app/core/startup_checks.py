"""Checks that the machine is ready to run the server, done once at startup.

Settings (app/core/config.py) check that values are well-formed. These checks look at
the world around the server: is the database reachable, does the Firebase key file
exist, can we write to the media folder?

All problems are collected and reported together, so one restart shows everything
that needs fixing.

Run it by hand before restarting a server (exit code 1 = not ready):
    venv/bin/python -m app.core.startup_checks
"""

import logging
import os
import sys
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.core.config import Settings, settings
from app.core.database import engine

logger = logging.getLogger(__name__)


def collect_problems(cfg: Settings = settings, db_engine: Engine = engine) -> list[str]:
    problems: list[str] = []

    if cfg.PUSH_ENABLED and not Path(cfg.FIREBASE_CREDENTIALS).is_file():
        problems.append(
            f"Firebase key file not found: {cfg.FIREBASE_CREDENTIALS} "
            "(relative paths start from the directory the server runs in)"
        )

    media_root = Path(cfg.MEDIA_ROOT)
    try:
        media_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        problems.append(f"Cannot create MEDIA_ROOT {media_root}: {exc.strerror or exc}")
    else:
        if not os.access(media_root, os.W_OK | os.X_OK):
            problems.append(f"MEDIA_ROOT {media_root} is not writable by this user")

    try:
        with db_engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # any failure means "not ready"; keep only the first line
        first_line = (str(exc).strip().splitlines() or [""])[0]
        problems.append(f"Cannot connect to the database: {type(exc).__name__}: {first_line}")

    return problems


def run_startup_checks(cfg: Settings = settings, db_engine: Engine = engine) -> None:
    if cfg.DEBUG:
        logger.warning("DEBUG=True: fine on a laptop, but it must be False on a real server")
    problems = collect_problems(cfg, db_engine)
    if problems:
        raise RuntimeError(
            "Server is not ready to start:\n" + "\n".join(f"  - {p}" for p in problems)
        )
    logger.info("Startup checks passed")


if __name__ == "__main__":
    found = collect_problems()
    if found:
        sys.exit("NOT READY:\n" + "\n".join(f"  - {p}" for p in found))
    print("All startup checks passed")

"""Is this board allowed to talk to the backend? (step 1.7)

The broker already refuses boards that are stolen, retired or revoked (steps 1.5 and 1.6). This
is the backend's OWN check, a third layer for the gaps between those locks: messages already in
flight when a board is blocked, and any mistake in the broker's guest list.

The rule is the same one the broker's guest list uses (tools/revocation/acl_sync.py), and a test
makes sure the two never drift apart:

    the board is in the registry
    AND its status is `unclaimed` or `active`
    AND it has an operating certificate that is not revoked and not expired.

Anything else is refused: a board that is not in the registry at all gets nothing. There is no
"old prototype" exception.

Speed: a board sends many messages, and one thread reads them all, so each answer is remembered
for a few seconds. When an administrator blocks a board through this backend, its answer is
forgotten at once (`invalidate`), so the block takes effect immediately.
"""

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import exists, func
from sqlalchemy.orm import Session

from app.models.device import CertificatePurpose, Device, DeviceCertificate, DeviceStatus

logger = logging.getLogger(__name__)

ALLOWED_STATUSES = frozenset({DeviceStatus.UNCLAIMED.value, DeviceStatus.ACTIVE.value})

FRESH_FOR = 15.0  # seconds an answer is trusted without asking the database again
STALE_OK_FOR = 60.0  # if the database is unreachable, the last answer may be used this long
MAX_ENTRIES = 50_000  # never grow without limit (device ids come from the network)
LOG_EVERY = 60.0  # one log line per blocked board per minute, so a flood cannot fill the logs


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: str  # short, for logs only


ALLOWED = Verdict(True, "allowed")


class BoardNotAllowed(Exception):
    """A command was addressed to a board that is not allowed (answered to the app as 409)."""

    def __init__(self, serial: str, reason: str) -> None:
        super().__init__(f"{serial}: {reason}")
        self.serial = serial
        self.reason = reason


def lookup(db: Session, serial: str) -> Verdict:
    """Ask the registry. No memory: this is the rule itself."""
    live_operating_certificate = exists().where(
        DeviceCertificate.device_id == Device.id,
        DeviceCertificate.purpose == CertificatePurpose.OPERATING.value,
        DeviceCertificate.revoked_at.is_(None),
        DeviceCertificate.not_after > func.now(),
    )
    row = (
        db.query(Device.status, live_operating_certificate)
        .filter(Device.serial == serial)
        .one_or_none()
    )
    if row is None:
        return Verdict(False, "not in the registry")
    status, has_live_certificate = row
    if status not in ALLOWED_STATUSES:
        return Verdict(False, f"status is {status}")
    if not has_live_certificate:
        return Verdict(False, "no live operating certificate")
    return ALLOWED


class BoardGate:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._answers: dict[str, tuple[Verdict, float]] = {}
        self._logged: dict[str, float] = {}

    def check(self, db: Session, serial: str) -> Verdict:
        now = self._clock()
        with self._lock:
            cached = self._answers.get(serial)
        if cached is not None and now - cached[1] < FRESH_FOR:
            return cached[0]
        try:
            verdict = lookup(db, serial)
        except Exception:
            # The database could not answer. Use the last answer for a minute at most, then
            # refuse: when we cannot tell, the answer is no.
            db.rollback()
            logger.exception("Could not check board %r in the registry", serial)
            if cached is not None and now - cached[1] < STALE_OK_FOR:
                return cached[0]
            return Verdict(False, "registry unavailable")
        self._remember(serial, verdict, now)
        return verdict

    def _remember(self, serial: str, verdict: Verdict, now: float) -> None:
        with self._lock:
            if len(self._answers) >= MAX_ENTRIES and serial not in self._answers:
                self._answers = {
                    key: value
                    for key, value in self._answers.items()
                    if now - value[1] < STALE_OK_FOR
                }
                if len(self._answers) >= MAX_ENTRIES:
                    self._answers.clear()
            self._answers[serial] = (verdict, now)

    def invalidate(self, serial: str | None = None) -> None:
        """Forget one board's answer (or all of them): called when an administrator changes it."""
        with self._lock:
            if serial is None:
                self._answers.clear()
            else:
                self._answers.pop(serial, None)

    def log_blocked(self, serial: str, verdict: Verdict, what: str) -> None:
        """Say that something was dropped, but at most once a minute per board."""
        now = self._clock()
        with self._lock:
            last = self._logged.get(serial)
            if last is not None and now - last < LOG_EVERY:
                return
            if len(self._logged) >= MAX_ENTRIES:
                self._logged.clear()
            self._logged[serial] = now
        # The id comes from the network: show it in a form that cannot break the log line.
        logger.warning("Blocked %s from %r: %s", what, serial[:100], verdict.reason)


gate = BoardGate()


def require_allowed(db: Session, serial: str) -> None:
    """For commands going OUT to a board. Raises BoardNotAllowed if it may not receive them."""
    verdict = gate.check(db, serial)
    if not verdict.allowed:
        gate.log_blocked(serial, verdict, "a command")
        raise BoardNotAllowed(serial, verdict.reason)

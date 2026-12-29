# app/core/device_auth.py
#
# Authentication for the board/camera firmware (NOT for the phone app) — step 1.8.
#
# A board proves itself with its CERTIFICATE, not with a shared key:
#   * port 8444 (operating certificate)  -> nginx sets  X-Device-Cert   -> `current_device`
#   * port 8445 (birth certificate)      -> nginx sets  X-Enroll-Cert   -> `enrolling_device`
# The two headers are never mixed: an operating certificate is useless on the enrollment endpoint
# and a birth certificate is useless everywhere except there. See docs/DEVICE-API.md.
#
# Every failure to identify a board answers the same 401, so a caller learns nothing about which
# boards or certificates exist. A known board that is blocked answers 403 "This device is not available".

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.models.device import CertificatePurpose, Device, DeviceCertificate
from app.models.vehicle import Vehicle
from app.services import board_gate, device_identity

logger = logging.getLogger(__name__)

OPERATING_HEADER = "X-Device-Cert"
ENROLLMENT_HEADER = "X-Enroll-Cert"


@dataclass(frozen=True)
class DeviceIdentity:
    device: Device
    certificate: DeviceCertificate


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid device credentials",
        headers={"WWW-Authenticate": "Certificate"},
    )


def _blocked() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN, detail="This device is not available"
    )


def _identify(
    db: Session,
    header: str | None,
    *,
    tree: str,
    trust_file: str,
    purpose: CertificatePurpose,
) -> DeviceIdentity:
    """Certificate -> registry row, or 401. Does not decide whether the board is allowed."""
    if not trust_file:
        # Fail closed: a server with no trust file cannot tell good certificates from bad ones.
        raise HTTPException(
            status_code=503, detail="Device access is not configured on this server"
        )
    if not header:
        raise _unauthorized()
    try:
        presented = device_identity.verify(header, tree=tree, trust_file=trust_file)
    except device_identity.IdentityError as exc:
        logger.warning("Device certificate refused (%s tree): %s", tree, exc)
        raise _unauthorized() from None

    row = db.execute(
        select(DeviceCertificate, Device)
        .join(Device, Device.id == DeviceCertificate.device_id)
        .where(
            DeviceCertificate.fingerprint_sha256 == presented.fingerprint,
            DeviceCertificate.purpose == purpose.value,
        )
    ).first()
    if row is None or row[1].serial != presented.serial:
        logger.warning("Device certificate refused: not registered for %.100r", presented.serial)
        raise _unauthorized()
    certificate, device = row
    now = datetime.now(UTC)
    if certificate.revoked_at is not None or not (
        certificate.not_before <= now < certificate.not_after
    ):
        logger.warning("Device certificate refused: revoked or expired (%.100r)", presented.serial)
        raise _unauthorized()
    return DeviceIdentity(device=device, certificate=certificate)


def current_device(
    x_device_cert: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> DeviceIdentity:
    """A board with a live OPERATING certificate that the registry still allows."""
    identity = _identify(
        db,
        x_device_cert,
        tree=device_identity.OPERATING,
        trust_file=settings.OPERATING_TRUST_FILE,
        purpose=CertificatePurpose.OPERATING,
    )
    serial = identity.device.serial
    verdict = board_gate.gate.check(db, serial)
    if not verdict.allowed:
        board_gate.gate.log_blocked(serial, verdict, "a device request")
        raise _blocked()
    return identity


def enrolling_device(
    x_enroll_cert: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> DeviceIdentity:
    """A board with a live BIRTH certificate whose status still allows it to ask for an operating one.

    It does not need a live operating certificate (that is exactly what it is asking for, and what
    it lacks after the first one expires), but a stolen or retired board gets nothing.
    """
    identity = _identify(
        db,
        x_enroll_cert,
        tree=device_identity.ENROLLMENT,
        trust_file=settings.ENROLLMENT_TRUST_FILE,
        purpose=CertificatePurpose.BIRTH,
    )
    if identity.device.status not in board_gate.ALLOWED_STATUSES:
        logger.warning(
            "Enrollment refused for %.100r: status %s",
            identity.device.serial,
            identity.device.status,
        )
        raise _blocked()
    return identity


def get_device_vehicle(
    identity: DeviceIdentity = Depends(current_device),
    db: Session = Depends(get_db),
) -> Vehicle:
    """The vehicle this board is attached to (for the camera upload endpoints)."""
    vehicle = db.query(Vehicle).filter(Vehicle.device_id == identity.device.serial).first()
    if vehicle is None:
        raise HTTPException(status_code=409, detail="This device is not attached to a vehicle yet")
    return vehicle

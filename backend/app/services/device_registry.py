"""The rules for registering devices and their certificates (used by the factory API).

All the decisions live here, in plain functions, so they can be tested without HTTP and the
routes stay thin. Every function that changes data writes its audit entry in the SAME database
transaction; the caller commits once, so a change and its audit entry are saved together or
not at all.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.audit_event import ActorType
from app.models.device import CertificatePurpose, Device, DeviceCertificate, DeviceStatus
from app.services.audit import record_audit

# Serial numbers by environment, so a staging box can never be registered as a production one.
SERIAL_PATTERNS = {
    "production": re.compile(r"^AGS-\d{6}$"),
    "staging": re.compile(r"^STG-\d{6}$"),
    "development": re.compile(r"^(AGS|STG)-\d{6}$"),
}

# The longest certificate we will record, per kind (the tool issues 5 years and 1 year; a little
# slack is allowed). Anything longer means a mistake or a tampered request.
MAX_VALIDITY_DAYS = {
    CertificatePurpose.BIRTH: 5 * 365 + 30,
    CertificatePurpose.OPERATING: 365 + 35,
}
FUTURE_SKEW = timedelta(days=1)  # a certificate may start "tomorrow" if clocks differ a little

# Statuses in which the factory may still work on a device. Once a customer owns it (active),
# or it is stolen or retired, the factory has no business touching it.
FACTORY_EDITABLE = {DeviceStatus.MANUFACTURED.value, DeviceStatus.UNCLAIMED.value}


class RegistryError(Exception):
    """A rule was broken. `status_code` is the HTTP status to answer with."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


@dataclass
class Outcome:
    """The result of a registry call: `created` is False when it was a harmless repeat."""

    created: bool
    device: Device | None = None
    certificate: DeviceCertificate | None = None


def validate_serial(serial: str) -> None:
    pattern = SERIAL_PATTERNS[settings.ENVIRONMENT]
    if not pattern.match(serial):
        raise RegistryError(
            422,
            f"serial {serial!r} does not match the {settings.ENVIRONMENT} format "
            f"({pattern.pattern})",
        )


def get_device(db: Session, serial: str) -> Device:
    device = db.query(Device).filter(Device.serial == serial).first()
    if device is None:
        raise RegistryError(404, "Device not found")
    return device


def _is_live(cert: DeviceCertificate, now: datetime) -> bool:
    return cert.revoked_at is None and cert.not_after > now


# ── register a device ────────────────────────────────────────────────────────
def create_device(
    db: Session, *, serial: str, hardware_revision: str, actor_id: int, ip: str | None
) -> Outcome:
    validate_serial(serial)
    existing = db.query(Device).filter(Device.serial == serial).first()
    if existing is not None:
        if existing.hardware_revision == hardware_revision:
            return Outcome(created=False, device=existing)  # a retry: same answer, no change
        raise RegistryError(409, "Serial already registered with a different hardware revision")

    device = Device(
        serial=serial,
        hardware_revision=hardware_revision,
        status=DeviceStatus.MANUFACTURED.value,
    )
    db.add(device)
    record_audit(
        db,
        action="device.created",
        actor_type=ActorType.USER,
        actor_id=actor_id,
        target_type="device",
        target_id=serial,
        ip=ip,
        details={"hardware_revision": hardware_revision},
    )
    db.flush()
    return Outcome(created=True, device=device)


# ── record a certificate ─────────────────────────────────────────────────────
def register_certificate(
    db: Session,
    *,
    serial: str,
    purpose: CertificatePurpose,
    cert_serial: str,
    fingerprint_sha256: str,
    not_before: datetime,
    not_after: datetime,
    actor_id: int,
    ip: str | None,
    now: datetime | None = None,
) -> Outcome:
    now = now or datetime.now(UTC)
    device = get_device(db, serial)

    same = (
        db.query(DeviceCertificate)
        .filter(DeviceCertificate.fingerprint_sha256 == fingerprint_sha256)
        .first()
    )
    if same is not None:
        identical = (
            same.device_id == device.id
            and same.purpose == purpose.value
            and same.cert_serial == cert_serial
            and same.not_before == not_before
            and same.not_after == not_after
        )
        if identical:
            return Outcome(created=False, device=device, certificate=same)  # a retry
        raise RegistryError(409, "This certificate fingerprint is already registered")

    if device.status not in FACTORY_EDITABLE:
        raise RegistryError(409, f"Device is {device.status}: certificates cannot be added here")
    if not_after <= not_before:
        raise RegistryError(422, "not_after must be later than not_before")
    if not_after <= now:
        raise RegistryError(422, "The certificate has already expired")
    if not_before > now + FUTURE_SKEW:
        raise RegistryError(422, "not_before is too far in the future")
    if not_after - not_before > timedelta(days=MAX_VALIDITY_DAYS[purpose]):
        raise RegistryError(
            422,
            f"A {purpose.value} certificate may be valid for at most {MAX_VALIDITY_DAYS[purpose]} days",
        )

    already = [c for c in device.certificates if c.purpose == purpose.value and _is_live(c, now)]
    if already:
        raise RegistryError(409, f"The device already has a live {purpose.value} certificate")

    cert = DeviceCertificate(
        device_id=device.id,
        purpose=purpose.value,
        cert_serial=cert_serial,
        fingerprint_sha256=fingerprint_sha256,
        not_before=not_before,
        not_after=not_after,
    )
    db.add(cert)
    record_audit(
        db,
        action="device.certificate_registered",
        actor_type=ActorType.USER,
        actor_id=actor_id,
        target_type="device",
        target_id=serial,
        ip=ip,
        details={
            "purpose": purpose.value,
            "cert_serial": cert_serial,
            "fingerprint": fingerprint_sha256,
        },
    )
    db.flush()
    return Outcome(created=True, device=device, certificate=cert)


# ── change a device's status (factory only: release a good board, retire a failed one) ──
def change_status(
    db: Session,
    *,
    serial: str,
    new_status: DeviceStatus,
    reason: str | None,
    actor_id: int,
    ip: str | None,
    now: datetime | None = None,
) -> Outcome:
    now = now or datetime.now(UTC)
    device = get_device(db, serial)
    old_status = device.status

    if new_status.value == old_status:
        return Outcome(created=False, device=device)  # already there: a retry

    if new_status is DeviceStatus.UNCLAIMED:
        if old_status != DeviceStatus.MANUFACTURED.value:
            raise RegistryError(409, f"A {old_status} device cannot become unclaimed")
        have = {c.purpose for c in device.certificates if _is_live(c, now)}
        missing = sorted({p.value for p in CertificatePurpose} - have)
        if missing:
            raise RegistryError(
                409, "Cannot release the board: missing live certificate(s): " + ", ".join(missing)
            )
        revoked = 0
    elif new_status is DeviceStatus.RETIRED:
        if old_status not in FACTORY_EDITABLE:
            raise RegistryError(409, f"A {old_status} device cannot be retired by the factory")
        if not reason or len(reason.strip()) < 3:
            raise RegistryError(422, "A reason is required to retire a device")
        revoked = 0
        for cert in device.certificates:
            if cert.revoked_at is None:
                cert.revoked_at = now
                cert.revoke_reason = f"factory: {reason.strip()}"[:200]
                revoked += 1
    else:
        raise RegistryError(422, "The factory may only set unclaimed or retired")

    device.status = new_status.value
    details: dict[str, object] = {"from": old_status, "to": new_status.value}
    if reason:
        details["reason"] = reason.strip()[:200]
    if revoked:
        details["certificates_revoked"] = revoked
    record_audit(
        db,
        action="device.status_changed",
        actor_type=ActorType.USER,
        actor_id=actor_id,
        target_type="device",
        target_id=serial,
        ip=ip,
        details=details,
    )
    db.flush()
    return Outcome(created=True, device=device)


# ── admin actions: block a stolen board, restore it, retire it, revoke one certificate ──
ADMIN_STATUSES = {
    DeviceStatus.STOLEN.value,
    DeviceStatus.ACTIVE.value,
    DeviceStatus.RETIRED.value,
}
MIN_REASON = 3


def _require_reason(reason: str | None) -> str:
    if not reason or len(reason.strip()) < MIN_REASON:
        raise RegistryError(422, "A reason is required")
    return reason.strip()[:200]


def admin_change_status(
    db: Session,
    *,
    serial: str,
    new_status: DeviceStatus,
    reason: str | None,
    actor_id: int,
    ip: str | None,
    now: datetime | None = None,
) -> Outcome:
    """Block (stolen), restore (back to active) or permanently retire a board.

    * stolen  is reversible: certificates stay valid, but the broker's allow-list drops the board
      within about a minute and the backend ignores it (step 1.7).
    * retired is permanent: every live certificate is revoked as well.
    """
    now = now or datetime.now(UTC)
    device = get_device(db, serial)
    old_status = device.status
    if new_status.value not in ADMIN_STATUSES:
        raise RegistryError(422, "An administrator may set stolen, active or retired")
    if new_status.value == old_status:
        return Outcome(created=False, device=device)  # already there: a retry
    reason_text = _require_reason(reason)

    if old_status == DeviceStatus.RETIRED.value:
        raise RegistryError(409, "A retired device cannot be changed")
    if new_status is DeviceStatus.STOLEN and old_status != DeviceStatus.ACTIVE.value:
        raise RegistryError(
            409, f"Only an active device can be marked stolen (this one is {old_status})"
        )
    if new_status is DeviceStatus.ACTIVE and old_status != DeviceStatus.STOLEN.value:
        raise RegistryError(
            409, f"Only a stolen device can be restored to active (this one is {old_status})"
        )

    revoked = 0
    if new_status is DeviceStatus.RETIRED:
        for cert in device.certificates:
            if cert.revoked_at is None:
                cert.revoked_at = now
                cert.revoke_reason = f"admin: {reason_text}"[:200]
                revoked += 1

    device.status = new_status.value
    details: dict[str, object] = {
        "from": old_status,
        "to": new_status.value,
        "reason": reason_text,
        "via": "admin",
    }
    if revoked:
        details["certificates_revoked"] = revoked
    record_audit(
        db,
        action="device.status_changed",
        actor_type=ActorType.USER,
        actor_id=actor_id,
        target_type="device",
        target_id=serial,
        ip=ip,
        details=details,
    )
    db.flush()
    return Outcome(created=True, device=device)


def revoke_certificate(
    db: Session,
    *,
    serial: str,
    purpose: CertificatePurpose,
    reason: str | None,
    actor_id: int,
    ip: str | None,
    now: datetime | None = None,
) -> Outcome:
    """Revoke the live certificate of one kind. Repeating the call changes nothing."""
    now = now or datetime.now(UTC)
    device = get_device(db, serial)
    reason_text = _require_reason(reason)
    of_kind = [c for c in device.certificates if c.purpose == purpose.value]
    if not of_kind:
        raise RegistryError(404, f"The device has no {purpose.value} certificate")
    to_revoke = [c for c in of_kind if c.revoked_at is None]
    if not to_revoke:
        return Outcome(created=False, device=device)  # already revoked: a retry

    for cert in to_revoke:
        cert.revoked_at = now
        cert.revoke_reason = f"admin: {reason_text}"[:200]
        record_audit(
            db,
            action="device.certificate_revoked",
            actor_type=ActorType.USER,
            actor_id=actor_id,
            target_type="device",
            target_id=serial,
            ip=ip,
            details={
                "purpose": purpose.value,
                "cert_serial": cert.cert_serial,
                "fingerprint": cert.fingerprint_sha256,
                "reason": reason_text,
            },
        )
    db.flush()
    return Outcome(created=True, device=device)

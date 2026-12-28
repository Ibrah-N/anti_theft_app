"""Storing and reporting on signed revocation lists (step 1.6b).

The server NEVER signs a list and holds no CA key. It only:
  * tells the signer which operating certificates are revoked (`revoked_certificates`);
  * checks a signed list the provisioning computer uploads, and stores it (`publish`);
  * reports what is stored and whether a new list is needed (`status`).

All the rules for "is this list trustworthy" live in tools/pki/crl.py, shared with the signer and
with the broker's installer, so all three agree. This module loads that one file.
"""

import importlib.util
import re
import sys
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from types import ModuleType

from cryptography import x509
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.audit_event import ActorType
from app.models.crl_publication import CrlPublication
from app.models.device import CertificatePurpose, Device, DeviceCertificate
from app.services.audit import record_audit
from app.services.device_registry import RegistryError

KEEP_PER_ISSUER = 10  # older lists are deleted; the audit log keeps the history
_HEX = re.compile(r"^[0-9a-f]{1,40}$")
_LIBRARY = Path(__file__).resolve().parents[3] / "tools" / "pki" / "crl.py"


@lru_cache(maxsize=1)
def _lib() -> ModuleType:
    if not _LIBRARY.is_file():
        raise RegistryError(503, "Revocation lists are not installed on this server")
    spec = importlib.util.spec_from_file_location("vigilx_pki_crl", _LIBRARY)
    if spec is None or spec.loader is None:  # pragma: no cover
        raise RegistryError(503, "Revocation lists are not installed on this server")
    module = importlib.util.module_from_spec(spec)
    sys.modules["vigilx_pki_crl"] = module  # dataclasses need the module to be findable
    spec.loader.exec_module(module)
    return module


def _issuing_cas() -> list[x509.Certificate]:
    path = settings.OPERATING_TRUST_FILE
    if not path:
        raise RegistryError(503, "Revocation lists are not configured on this server")
    lib = _lib()
    try:
        certs = lib.read_certificates(Path(path).read_bytes())
    except (OSError, lib.CrlError):
        raise RegistryError(503, "The trust file for revocation lists cannot be read") from None
    cas: list[x509.Certificate] = lib.issuing_cas(certs)
    if not cas:
        raise RegistryError(503, "The trust file holds no issuing CA")
    return cas


def _revoked_rows(db: Session, now: datetime) -> list[tuple[DeviceCertificate, str]]:
    """Revoked operating certificates that have not yet expired (an expired one needs no entry)."""
    stmt = (
        select(DeviceCertificate, Device.serial)
        .join(Device, Device.id == DeviceCertificate.device_id)
        .where(
            DeviceCertificate.purpose == CertificatePurpose.OPERATING.value,
            DeviceCertificate.revoked_at.is_not(None),
            DeviceCertificate.not_after > now,
        )
        .order_by(DeviceCertificate.id)
    )
    return [(cert, serial) for cert, serial in db.execute(stmt).all()]


def revoked_certificates(db: Session, now: datetime | None = None) -> dict[str, object]:
    now = now or datetime.now(UTC)
    listed, skipped = [], 0
    for cert, device_serial in _revoked_rows(db, now):
        if not _HEX.fullmatch(cert.cert_serial.lower()):
            skipped += 1  # cannot be put on a list; the signer shows a warning
            continue
        listed.append(
            {
                "cert_serial": cert.cert_serial.lower(),
                "device_serial": device_serial,
                "revoked_at": cert.revoked_at,
                "not_after": cert.not_after,
            }
        )
    return {"generated_at": now, "certificates": listed, "skipped_invalid": skipped}


def _latest(db: Session, fingerprint: str) -> CrlPublication | None:
    return db.scalars(
        select(CrlPublication)
        .where(CrlPublication.issuer_fingerprint == fingerprint)
        .order_by(CrlPublication.crl_number.desc())
        .limit(1)
    ).first()


def publish(
    db: Session,
    *,
    pem: str,
    uploader_id: int,
    ip: str | None,
    now: datetime | None = None,
) -> tuple[CrlPublication, bool]:
    """Check a signed list and store it. Returns (row, created); created is False for a retry."""
    now = now or datetime.now(UTC)
    lib = _lib()
    data = pem.strip().encode() + b"\n"
    try:
        info = lib.verify_crl(data, _issuing_cas(), now=now)
    except lib.CrlError as exc:
        raise RegistryError(422, f"The list was refused: {exc}") from None

    same_number = db.scalars(
        select(CrlPublication).where(
            CrlPublication.issuer_fingerprint == info.issuer_fingerprint,
            CrlPublication.crl_number == info.number,
        )
    ).first()
    if same_number is not None:
        if same_number.pem.strip() == data.decode().strip():
            return same_number, False  # the very same list again: a retry
        raise RegistryError(409, f"A different list with number {info.number} is already stored")
    newest = _latest(db, info.issuer_fingerprint)
    if newest is not None and info.number <= newest.crl_number:
        raise RegistryError(
            409,
            f"The list is older than the stored one (number {info.number}, stored "
            f"{newest.crl_number}). An older list is never accepted.",
        )

    row = CrlPublication(
        issuer_fingerprint=info.issuer_fingerprint,
        issuer_subject=info.issuer_subject,
        crl_number=info.number,
        this_update=info.this_update,
        next_update=info.next_update,
        revoked_count=len(info.revoked),
        pem=data.decode(),
        uploaded_by_id=uploader_id,
    )
    db.add(row)
    db.flush()
    keep = (
        select(CrlPublication.id)
        .where(CrlPublication.issuer_fingerprint == info.issuer_fingerprint)
        .order_by(CrlPublication.crl_number.desc())
        .limit(KEEP_PER_ISSUER)
    )
    db.execute(
        delete(CrlPublication).where(
            CrlPublication.issuer_fingerprint == info.issuer_fingerprint,
            CrlPublication.id.not_in(keep),
        )
    )
    record_audit(
        db,
        action="crl.published",
        actor_type=ActorType.USER,
        actor_id=uploader_id,
        target_type="crl",
        target_id=info.issuer_fingerprint[:16],
        ip=ip,
        details={
            "issuer": info.issuer_subject,
            "number": info.number,
            "revoked_count": len(info.revoked),
            "next_update": info.next_update.isoformat(),
        },
    )
    db.flush()
    return row, True


def status(db: Session, now: datetime | None = None) -> dict[str, object]:
    now = now or datetime.now(UTC)
    lib = _lib()
    issuers: list[dict[str, object]] = []
    on_a_list: set[int] = set()
    days: list[float] = []
    for ca in _issuing_cas():
        fingerprint = lib.fingerprint(ca)
        entry: dict[str, object] = {
            "subject": ca.subject.rfc4514_string(),
            "fingerprint": fingerprint,
            "has_list": False,
        }
        row = _latest(db, fingerprint)
        if row is not None:
            listed = {r.serial_number for r in x509.load_pem_x509_crl(row.pem.encode())}
            on_a_list |= listed
            left = round((row.next_update - now).total_seconds() / 86400, 1)
            days.append(left)
            entry.update(
                has_list=True,
                number=row.crl_number,
                this_update=row.this_update,
                next_update=row.next_update,
                days_left=left,
                revoked_count=row.revoked_count,
            )
        issuers.append(entry)
    pending = 0
    for cert, _serial in _revoked_rows(db, now):
        try:
            if int(cert.cert_serial, 16) not in on_a_list:
                pending += 1
        except ValueError:
            continue
    return {
        "generated_at": now,
        "issuers": issuers,
        "pending_revocations": pending,
        "oldest_days_left": min(days) if days else None,
    }


def count_lists(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(CrlPublication)) or 0

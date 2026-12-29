"""A board asks for an operating certificate (step 1.8).

The board sends a certificate request (CSR). We accept only what a vigilX board really sends and
write it down; we sign nothing (the Operating CA key is not on this server). The rules mirror
tools/pki/pki.py `check_csr`, so a request that would be refused at signing is refused here, early.
"""

from datetime import UTC, datetime, timedelta

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.device_auth import DeviceIdentity
from app.models.audit_event import ActorType
from app.models.enrollment_request import EnrollmentRequest, EnrollmentStatus
from app.services.audit import record_audit
from app.services.device_registry import RegistryError

MAX_CSR_CHARS = 4000  # a real request is ~300 characters
MAX_REQUESTS_PER_DAY = 10  # per board: a broken board must not fill the table


def check_csr(pem: str, serial: str) -> tuple[x509.CertificateSigningRequest, str]:
    """Return (request, SHA-256 of its public key). Raise RegistryError(422) if it is not acceptable."""
    if len(pem) > MAX_CSR_CHARS:
        raise RegistryError(422, "The request is too large")
    try:
        csr = x509.load_pem_x509_csr(pem.strip().encode("ascii") + b"\n")
    except (ValueError, UnicodeEncodeError):
        raise RegistryError(422, "The request is not a PEM certificate request") from None
    try:
        signature_ok = csr.is_signature_valid
        key = csr.public_key()  # a damaged key raises here, not when the request is loaded
    except (ValueError, UnsupportedAlgorithm):
        raise RegistryError(422, "The request is damaged") from None
    if not signature_ok:
        raise RegistryError(422, "The request's signature is invalid")
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise RegistryError(422, "The request's key must be ECDSA P-256")
    if not isinstance(csr.signature_hash_algorithm, hashes.SHA256):
        raise RegistryError(422, "The request must be signed with SHA-256")
    names = list(csr.subject)
    if len(names) != 1 or names[0].oid != NameOID.COMMON_NAME or str(names[0].value) != serial:
        # A board can ask only for a certificate in its OWN name, never in another board's.
        raise RegistryError(422, "The request's name must be exactly this device's serial")
    if len(csr.extensions) or len(list(csr.attributes)):
        raise RegistryError(422, "The request must not ask for extensions or attributes")
    der = key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return csr, _sha256(der)


def _sha256(data: bytes) -> str:
    digest = hashes.Hash(hashes.SHA256())
    digest.update(data)
    return digest.finalize().hex()


def submit(
    db: Session, identity: DeviceIdentity, *, csr_pem: str, ip: str | None
) -> tuple[EnrollmentRequest, bool]:
    """Record the request. Returns (row, created). Sending the same request again is a harmless retry."""
    device = identity.device
    _, key_fingerprint = check_csr(csr_pem, device.serial)

    same = db.scalars(
        select(EnrollmentRequest).where(
            EnrollmentRequest.device_id == device.id,
            EnrollmentRequest.public_key_fingerprint == key_fingerprint,
            EnrollmentRequest.status == EnrollmentStatus.PENDING.value,
        )
    ).first()
    if same is not None:
        return same, False

    since = datetime.now(UTC) - timedelta(days=1)
    recent = db.scalar(
        select(func.count())
        .select_from(EnrollmentRequest)
        .where(EnrollmentRequest.device_id == device.id, EnrollmentRequest.created_at > since)
    )
    if (recent or 0) >= MAX_REQUESTS_PER_DAY:
        raise RegistryError(429, "Too many requests from this device today")

    # A newer request replaces older waiting ones: only the latest key is ever signed.
    db.execute(
        update(EnrollmentRequest)
        .where(
            EnrollmentRequest.device_id == device.id,
            EnrollmentRequest.status == EnrollmentStatus.PENDING.value,
        )
        .values(status=EnrollmentStatus.SUPERSEDED.value)
    )
    row = EnrollmentRequest(
        device_id=device.id,
        birth_cert_fingerprint=identity.certificate.fingerprint_sha256,
        public_key_fingerprint=key_fingerprint,
        csr_pem=csr_pem.strip() + "\n",
        ip=ip,
    )
    db.add(row)
    db.flush()
    record_audit(
        db,
        action="device.enrollment_requested",
        actor_type=ActorType.DEVICE,
        actor_id=device.serial,
        target_type="device",
        target_id=device.serial,
        ip=ip,
        details={"request_id": row.id, "request_fingerprint": key_fingerprint},
    )
    return row, True


def pending(db: Session) -> list[tuple[EnrollmentRequest, str]]:
    """What the factory still has to sign: (request, device serial), oldest first."""
    from app.models.device import Device

    stmt = (
        select(EnrollmentRequest, Device.serial)
        .join(Device, Device.id == EnrollmentRequest.device_id)
        .where(EnrollmentRequest.status == EnrollmentStatus.PENDING.value)
        .order_by(EnrollmentRequest.id)
        .limit(500)
    )
    return [(row, serial) for row, serial in db.execute(stmt).all()]

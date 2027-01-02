"""A board asks for an operating certificate (step 1.8), and gets it (step 1.10).

The board sends a certificate request (CSR). We accept only what a vigilX board really sends and
write it down; we sign nothing (the Operating CA key is not on this server). The rules mirror
tools/pki/pki.py `check_csr`, so a request that would be refused at signing is refused here, early.

Two kinds of request, both ending in a new OPERATING certificate:
  * enrollment: made with the BIRTH certificate (first time, or after the operating one expired);
  * renewal: made with a still-valid OPERATING certificate, only in the last 60 days of its life.

The factory signs waiting requests in batches on the provisioning computer and hands each signed
certificate back here (`issue`). We check it completely before we store it, and the board collects it.
"""

from datetime import UTC, datetime, timedelta

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.device_auth import DeviceIdentity
from app.models.audit_event import ActorType
from app.models.device import CertificatePurpose, Device, DeviceCertificate
from app.models.enrollment_request import EnrollmentRequest, EnrollmentStatus, RequestKind
from app.services import board_gate, device_identity
from app.services.audit import record_audit
from app.services.device_registry import MAX_VALIDITY_DAYS, RegistryError

MAX_CSR_CHARS = 4000  # a real request is ~300 characters
MAX_REQUESTS_PER_DAY = 10  # per board: a broken board must not fill the table
RENEWAL_WINDOW = timedelta(days=60)  # a board may renew in the last 60 days of its certificate
MAX_LIVE_OPERATING = 2  # the old one and its replacement overlap until the old one expires
MAX_CERT_CHARS = 4000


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


def _live_operating(device: Device, now: datetime) -> list[DeviceCertificate]:
    return [
        c
        for c in device.certificates
        if c.purpose == CertificatePurpose.OPERATING.value
        and c.revoked_at is None
        and c.not_before <= now < c.not_after
    ]


def _used_keys(db: Session, device: Device) -> set[str]:
    """Every public key this board has had a certificate for, or has already asked us to certify."""
    keys = {c.public_key_sha256 for c in device.certificates if c.public_key_sha256}
    keys.update(
        db.scalars(
            select(EnrollmentRequest.public_key_fingerprint).where(
                EnrollmentRequest.device_id == device.id,
                EnrollmentRequest.status != EnrollmentStatus.PENDING.value,
            )
        )
    )
    return keys


def submit(
    db: Session,
    identity: DeviceIdentity,
    *,
    csr_pem: str,
    ip: str | None,
    kind: RequestKind = RequestKind.ENROLLMENT,
    now: datetime | None = None,
) -> tuple[EnrollmentRequest, bool]:
    """Record the request. Returns (row, created). Sending the same request again is a harmless retry."""
    now = now or datetime.now(UTC)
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

    if kind is RequestKind.RENEWAL:
        # Only in the last 60 days of the certificate in use, and only once per replacement.
        if identity.certificate.not_after - now > RENEWAL_WINDOW:
            raise RegistryError(
                409, "Too early to renew: this certificate has more than 60 days left"
            )
        if any(c.not_after - now > RENEWAL_WINDOW for c in _live_operating(device, now)):
            raise RegistryError(409, "A newer certificate has already been issued for this device")
    if key_fingerprint in _used_keys(db, device):
        raise RegistryError(422, "A new key is required: this key was used before")

    since = now - timedelta(days=1)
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
        kind=kind.value,
        ip=ip,
    )
    db.add(row)
    db.flush()
    record_audit(
        db,
        action=f"device.{'renewal' if kind is RequestKind.RENEWAL else 'enrollment'}_requested",
        actor_type=ActorType.DEVICE,
        actor_id=device.serial,
        target_type="device",
        target_id=device.serial,
        ip=ip,
        details={"request_id": row.id, "request_fingerprint": key_fingerprint},
    )
    return row, True


def pending(db: Session) -> list[tuple[EnrollmentRequest, Device]]:
    """What the factory still has to sign: (request, device), oldest first."""
    stmt = (
        select(EnrollmentRequest, Device)
        .join(Device, Device.id == EnrollmentRequest.device_id)
        .where(EnrollmentRequest.status == EnrollmentStatus.PENDING.value)
        .order_by(EnrollmentRequest.id)
        .limit(500)
    )
    return [(row, device) for row, device in db.execute(stmt).all()]


def collect(
    db: Session, identity: DeviceIdentity, request_id: int, kind: RequestKind
) -> EnrollmentRequest:
    """A board reads ITS OWN request (and the certificate, once issued). Anything else is 404."""
    row = db.get(EnrollmentRequest, request_id)
    if row is None or row.device_id != identity.device.id:
        raise RegistryError(404, "Request not found")
    if row.kind != kind.value:
        raise RegistryError(404, "Request not found")
    return row


def issue(
    db: Session,
    *,
    request_id: int,
    certificate_pem: str,
    actor_id: int,
    ip: str | None,
    now: datetime | None = None,
) -> tuple[EnrollmentRequest, bool]:
    """The factory hands back the signed certificate. We check EVERYTHING before storing it.

    Returns (request, created). Sending the same certificate again is a harmless retry.
    """
    now = now or datetime.now(UTC)
    row = db.get(EnrollmentRequest, request_id)
    if row is None:
        raise RegistryError(404, "Request not found")
    device = db.get(Device, row.device_id)
    if device is None:  # cannot happen (foreign key), but never guess
        raise RegistryError(404, "Device not found")

    try:
        certs = x509.load_pem_x509_certificates(certificate_pem.strip().encode("ascii") + b"\n")
    except (ValueError, UnicodeEncodeError):
        raise RegistryError(422, "The certificate is not PEM") from None
    if len(certs) != 1 or len(certificate_pem) > MAX_CERT_CHARS:
        raise RegistryError(422, "Send exactly one certificate")
    cert = certs[0]
    fingerprint = cert.fingerprint(hashes.SHA256()).hex()

    if row.status == EnrollmentStatus.ISSUED.value:
        if (
            row.certificate_pem
            and x509.load_pem_x509_certificate(row.certificate_pem.encode())
            .fingerprint(hashes.SHA256())
            .hex()
            == fingerprint
        ):
            return row, False  # a retry of the same hand-back
        raise RegistryError(409, "This request was already issued")
    if row.status != EnrollmentStatus.PENDING.value:
        raise RegistryError(409, f"This request is {row.status}, not waiting")
    if device.status not in board_gate.ALLOWED_STATUSES:
        raise RegistryError(409, f"Device is {device.status}: no certificate can be issued")

    try:
        presented = device_identity.verify_certificate(
            cert,
            tree=device_identity.OPERATING,
            trust_file=settings.OPERATING_TRUST_FILE,
            now=now,
        )
    except device_identity.IdentityError as exc:
        raise RegistryError(422, f"The certificate is not acceptable: {exc}") from None
    if presented.serial != device.serial:
        raise RegistryError(422, "The certificate is for a different device")
    public_der = cert.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    key_fingerprint = _sha256(public_der)
    if key_fingerprint != row.public_key_fingerprint:
        raise RegistryError(422, "The certificate is not for the key the board sent")
    lifetime = cert.not_valid_after_utc - cert.not_valid_before_utc
    if lifetime > timedelta(days=MAX_VALIDITY_DAYS[CertificatePurpose.OPERATING]):
        raise RegistryError(422, "The certificate is valid for longer than allowed")
    if (
        db.query(DeviceCertificate)
        .filter(DeviceCertificate.fingerprint_sha256 == fingerprint)
        .first()
    ):
        raise RegistryError(409, "This certificate fingerprint is already registered")
    if len(_live_operating(device, now)) >= MAX_LIVE_OPERATING:
        raise RegistryError(409, "The device already has two live operating certificates")

    db.add(
        DeviceCertificate(
            device_id=device.id,
            purpose=CertificatePurpose.OPERATING.value,
            cert_serial=presented.cert_serial,
            fingerprint_sha256=fingerprint,
            not_before=cert.not_valid_before_utc,
            not_after=cert.not_valid_after_utc,
            public_key_sha256=key_fingerprint,
        )
    )
    row.status = EnrollmentStatus.ISSUED.value
    row.certificate_pem = certificate_pem.strip() + "\n"
    row.issued_at = now
    record_audit(
        db,
        action="device.certificate_issued",
        actor_type=ActorType.USER,
        actor_id=actor_id,
        target_type="device",
        target_id=device.serial,
        ip=ip,
        details={
            "request_id": row.id,
            "kind": row.kind,
            "purpose": "operating",
            "cert_serial": presented.cert_serial,
            "fingerprint": fingerprint,
        },
    )
    db.flush()
    return row, True

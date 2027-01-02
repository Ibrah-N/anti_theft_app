"""Reading a board's certificate that nginx has already checked in the TLS handshake (step 1.8).

nginx proves the board holds the private key (that is what the handshake does) and passes us the
certificate in a header. Because the certificate itself is public, a header alone proves nothing, so:

  * nginx sets the header itself and ERASES any copy sent from outside (deploy/staging/nginx-*);
  * the backend listens on 127.0.0.1 only, so only nginx can reach it;
  * and we check the certificate AGAIN here, completely, against the right tree's trust file: signed
    by an issuing CA that sits under a root in the file, the right kind of CA (operating vs
    enrollment), inside its dates, a client certificate and not a CA. A certificate from the wrong
    tree, an expired one or a CA certificate fails here even if the header was forged.

Whether the certificate is revoked, and whether the board is allowed, is the registry's say (see
core/device_auth.py), so a revoked board is cut off at once and no list needs to reach nginx.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

MAX_HEADER_CHARS = 6000  # a real certificate is ~700; refuse absurd values before parsing
MAX_TRUST_BYTES = 200_000
_SERIAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")

OPERATING = "operating"
ENROLLMENT = "enrollment"
_CA_NAME = {OPERATING: "AGIES Operating CA ", ENROLLMENT: "AGIES Enrollment CA "}


class IdentityError(Exception):
    """The certificate is not acceptable. The reason is for the log only, never sent to the board."""


@dataclass(frozen=True)
class Presented:
    serial: str  # the board's name, from the certificate's common name
    fingerprint: str  # SHA-256 of the certificate, lower-case hex: how the registry knows it
    cert_serial: str  # the certificate's own serial number, lower-case hex
    not_after: datetime


@dataclass(frozen=True)
class _Trust:
    roots: tuple[x509.Certificate, ...]
    issuers: tuple[x509.Certificate, ...]


_cache: dict[str, tuple[tuple[int, int], _Trust]] = {}


def _is_self_signed(cert: x509.Certificate) -> bool:
    try:
        cert.verify_directly_issued_by(cert)
    except Exception:
        return False
    return True


def _is_ca(cert: x509.Certificate) -> bool:
    try:
        return cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    except x509.ExtensionNotFound:
        return False


def _load_trust(path: str) -> _Trust:
    """Read the trust file (cached until the file changes)."""
    if not path:
        raise IdentityError("no trust file is configured")
    file = Path(path)
    try:
        stat = file.stat()
        key = (stat.st_mtime_ns, stat.st_size)
        cached = _cache.get(path)
        if cached and cached[0] == key:
            return cached[1]
        if stat.st_size > MAX_TRUST_BYTES:
            raise IdentityError("the trust file is too large")
        certs = x509.load_pem_x509_certificates(file.read_bytes())
    except (OSError, ValueError):
        raise IdentityError("the trust file cannot be read") from None
    roots = tuple(c for c in certs if _is_ca(c) and _is_self_signed(c))
    issuers = tuple(c for c in certs if _is_ca(c) and not _is_self_signed(c))
    if not roots or not issuers:
        raise IdentityError("the trust file needs a root and an issuing CA")
    trust = _Trust(roots, issuers)
    _cache[path] = (key, trust)
    return trust


def _within(cert: x509.Certificate, now: datetime) -> bool:
    return cert.not_valid_before_utc <= now <= cert.not_valid_after_utc


def _signed_by(cert: x509.Certificate, issuer: x509.Certificate) -> bool:
    try:
        cert.verify_directly_issued_by(issuer)
    except Exception:
        return False
    return True


def _common_name(name: x509.Name) -> str:
    values = name.get_attributes_for_oid(NameOID.COMMON_NAME)
    return str(values[0].value) if len(values) == 1 else ""


def decode_header(value: str) -> x509.Certificate:
    """nginx sends the PEM URL-encoded (one line). Parse exactly one certificate."""
    if len(value) > MAX_HEADER_CHARS:
        raise IdentityError("the certificate header is too large")
    try:
        certs = x509.load_pem_x509_certificates(unquote(value).encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        raise IdentityError("the certificate header is not a certificate") from None
    if len(certs) != 1:
        raise IdentityError("the header must hold exactly one certificate")
    return certs[0]


def verify(header: str, *, tree: str, trust_file: str, now: datetime | None = None) -> Presented:
    """Return who the certificate says it is, or raise IdentityError. `tree` is 'operating' or 'enrollment'."""
    return verify_certificate(decode_header(header), tree=tree, trust_file=trust_file, now=now)


def verify_certificate(
    cert: x509.Certificate, *, tree: str, trust_file: str, now: datetime | None = None
) -> Presented:
    """The full check of one certificate (also used when the factory hands us a newly signed one).

    Whatever a hostile sender puts in it, the only thing that comes out is Presented or IdentityError.
    """
    try:
        return _verify_certificate(cert, tree=tree, trust_file=trust_file, now=now)
    except (ValueError, UnsupportedAlgorithm, TypeError):
        raise IdentityError("the certificate could not be read") from None


def _verify_certificate(
    cert: x509.Certificate, *, tree: str, trust_file: str, now: datetime | None
) -> Presented:
    now = now or datetime.now(UTC)
    trust = _load_trust(trust_file)

    issuer = next(
        (
            ca
            for ca in trust.issuers
            if _signed_by(cert, ca)
            and _common_name(ca.subject).startswith(_CA_NAME[tree])
            and _within(ca, now)
            and any(_signed_by(ca, root) and _within(root, now) for root in trust.roots)
        ),
        None,
    )
    if issuer is None:
        raise IdentityError(f"not signed by a trusted {tree} CA")
    if not _within(cert, now):
        raise IdentityError("the certificate is outside its dates")
    if _is_ca(cert):
        raise IdentityError("a CA certificate cannot be used as a device certificate")
    if not isinstance(cert.public_key(), ec.EllipticCurvePublicKey):
        raise IdentityError("the key is not an elliptic-curve key")
    try:
        usage = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    except x509.ExtensionNotFound:
        raise IdentityError("the certificate has no key purpose") from None
    if ExtendedKeyUsageOID.CLIENT_AUTH not in usage:
        raise IdentityError("the certificate is not a client certificate")
    serial = _common_name(cert.subject)
    if not _SERIAL.fullmatch(serial):
        raise IdentityError("the certificate's name is not a device serial")
    return Presented(
        serial=serial,
        fingerprint=cert.fingerprint(hashes.SHA256()).hex(),
        cert_serial=format(cert.serial_number, "x"),
        not_after=cert.not_valid_after_utc,
    )

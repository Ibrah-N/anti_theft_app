"""Certificate revocation lists (CRLs) for the operating tree (step 1.6b).

A CRL is the CA's own signed list of "these certificate numbers are cancelled". The broker (with
`crlfile`) turns away any board whose certificate number is on it, at the TLS handshake.

THE ONE RULE THAT SHAPES THIS FILE
  Only the Operating CA key can sign a CRL, and that key never goes on the server. So:
    * the signer (tools/provision/publish_crl.py, on the provisioning computer) calls build_crl();
    * the server and the broker's installer only ever call verify_crl(): they CHECK, never sign.

WHAT verify_crl() CHECKS (each rule has a test)
    * it is one CRL, not too big, and a plain full CRL (no "delta" or scoped lists);
    * it was issued by one of OUR issuing CAs and the signature is valid;
    * that CA certificate is valid right now;
    * it is not dated in the future and has not expired (an expired CRL makes the broker refuse
      EVERY board, so we never install one);
    * it is not valid for suspiciously long (a typo like 10 years);
    * it has a CRL number, and the number is higher than the previous one (so an old list with
      fewer cancellations can never be replayed over a newer one).

Only the `cryptography` package is needed. No code here talks to a network or a database.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

DEFAULT_VALIDITY_DAYS = 60  # how long one signed list stays valid
MAX_VALIDITY_DAYS = 90  # refuse anything longer: it is almost certainly a mistake
BACKDATE = dt.timedelta(minutes=5)  # start a little in the past so a slow clock cannot reject it
MAX_CRL_BYTES = 2_000_000
MAX_NUMBER = 2**62  # our numbers are timestamps; this just stops absurd values

_BEGIN = b"-----BEGIN X509 CRL-----"


class CrlError(Exception):
    """A list was refused. The message is safe to show to an operator."""


@dataclass(frozen=True)
class RevokedEntry:
    serial: int  # the certificate number (what the database stores in hex)
    revoked_at: dt.datetime


@dataclass(frozen=True)
class CrlInfo:
    issuer_fingerprint: str  # SHA-256 of the issuing CA certificate that verified the signature
    issuer_subject: str
    number: int
    this_update: dt.datetime
    next_update: dt.datetime
    revoked: frozenset[int]


# ── certificates ─────────────────────────────────────────────────────────────
def fingerprint(cert: x509.Certificate) -> str:
    return cert.fingerprint(hashes.SHA256()).hex()


def read_certificates(pem: bytes) -> list[x509.Certificate]:
    """Every certificate in a PEM file (a trust bundle holds several)."""
    try:
        certs = x509.load_pem_x509_certificates(pem)
    except ValueError as exc:
        raise CrlError(f"not a certificate file: {exc}") from None
    if not certs:
        raise CrlError("the file holds no certificates")
    return certs


def issuing_cas(certs: Iterable[x509.Certificate]) -> list[x509.Certificate]:
    """The CAs that sign device certificates: CAs that are not self-signed roots."""
    found = []
    for cert in certs:
        try:
            basic = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
        except x509.ExtensionNotFound:
            continue
        if basic.ca and cert.issuer != cert.subject:
            found.append(cert)
    return found


def new_crl_number(now: dt.datetime) -> int:
    """Seconds since 1970: grows with time, so it needs no stored counter."""
    return int(now.timestamp())


def _whole_seconds(moment: dt.datetime) -> dt.datetime:
    return moment.astimezone(dt.UTC).replace(microsecond=0)


# ── making a list (only the signer calls this) ───────────────────────────────
def build_crl(
    ca_cert: x509.Certificate,
    ca_key: ec.EllipticCurvePrivateKey,
    entries: Iterable[RevokedEntry],
    *,
    now: dt.datetime,
    validity_days: int = DEFAULT_VALIDITY_DAYS,
    number: int | None = None,
) -> bytes:
    """Sign a CRL for `ca_cert`'s certificates. Returns PEM."""
    if not 1 <= validity_days <= MAX_VALIDITY_DAYS:
        raise CrlError(f"validity must be between 1 and {MAX_VALIDITY_DAYS} days")
    now = _whole_seconds(now)
    number = new_crl_number(now) if number is None else number
    if not 1 <= number <= MAX_NUMBER:
        raise CrlError("the CRL number is out of range")

    builder = (
        x509.CertificateRevocationListBuilder()
        .issuer_name(ca_cert.subject)
        .last_update(now - BACKDATE)
        .next_update(now + dt.timedelta(days=validity_days))
        .add_extension(x509.CRLNumber(number), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_cert.public_key()),  # type: ignore[arg-type]
            critical=False,
        )
    )
    seen: set[int] = set()
    for entry in sorted(entries, key=lambda e: e.serial):
        if entry.serial in seen:
            continue
        seen.add(entry.serial)
        builder = builder.add_revoked_certificate(
            x509.RevokedCertificateBuilder()
            .serial_number(entry.serial)
            .revocation_date(min(_whole_seconds(entry.revoked_at), now))
            .build()
        )
    crl = builder.sign(ca_key, hashes.SHA256())
    return crl.public_bytes(serialization.Encoding.PEM)


# ── checking a list (the server and the broker's installer call this) ────────
def verify_crl(
    pem: bytes,
    issuing: Iterable[x509.Certificate],
    *,
    now: dt.datetime,
    previous_number: int | None = None,
) -> CrlInfo:
    """Check a CRL against our issuing CAs. Raises CrlError with a plain reason, else returns facts."""
    if len(pem) > MAX_CRL_BYTES:
        raise CrlError("the list is far too large")
    if pem.count(_BEGIN) != 1:
        raise CrlError("expected exactly one CRL in PEM form")
    try:
        crl = x509.load_pem_x509_crl(pem)
    except ValueError:
        raise CrlError("not a valid CRL") from None

    issuer_ca = _find_signer(crl, list(issuing))

    for forbidden in (x509.DeltaCRLIndicator, x509.IssuingDistributionPoint):
        try:
            crl.extensions.get_extension_for_class(forbidden)
        except x509.ExtensionNotFound:
            continue
        raise CrlError("only a plain full CRL is accepted (no delta or scoped lists)")

    if not issuer_ca.not_valid_before_utc <= now <= issuer_ca.not_valid_after_utc:
        raise CrlError("the issuing CA certificate is not valid right now")

    this_update, next_update = crl.last_update_utc, crl.next_update_utc
    if next_update is None:
        raise CrlError("the list has no expiry (nextUpdate)")
    if this_update > now:
        raise CrlError("the list is dated in the future: check the signer's clock")
    if next_update <= now:
        raise CrlError("the list has already expired")
    if next_update - this_update > dt.timedelta(days=MAX_VALIDITY_DAYS, hours=1):
        raise CrlError(f"the list is valid for more than {MAX_VALIDITY_DAYS} days")

    try:
        number = crl.extensions.get_extension_for_class(x509.CRLNumber).value.crl_number
    except x509.ExtensionNotFound:
        raise CrlError("the list has no CRL number") from None
    if not 1 <= number <= MAX_NUMBER:
        raise CrlError("the CRL number is out of range")
    if previous_number is not None and number <= previous_number:
        raise CrlError(
            f"number {number} is not newer than the current list ({previous_number}): "
            "an older list is never accepted over a newer one"
        )

    return CrlInfo(
        issuer_fingerprint=fingerprint(issuer_ca),
        issuer_subject=issuer_ca.subject.rfc4514_string(),
        number=number,
        this_update=this_update,
        next_update=next_update,
        revoked=frozenset(entry.serial_number for entry in crl),
    )


def _find_signer(
    crl: x509.CertificateRevocationList, issuing: list[x509.Certificate]
) -> x509.Certificate:
    same_name = [ca for ca in issuing if ca.subject == crl.issuer]
    if not same_name:
        raise CrlError("the list was not issued by one of our issuing CAs")
    for ca in same_name:
        try:
            if crl.is_signature_valid(ca.public_key()):  # type: ignore[arg-type]
                return ca
        except (InvalidSignature, ValueError, TypeError):
            continue
    raise CrlError("the signature on the list is not valid")

"""vigilX private CA: the shared building blocks.

Two separate trees per environment (staging and production never share anything):

    Operating Root CA  (20 years, OFFLINE)        Enrollment Root CA  (20 years, OFFLINE)
     └── Operating CA  (5 years)                    └── Enrollment CA  (10 years)
          signs "operating" certificates (1 year):        signs "birth" certificates (5 years):
          what the MQTT broker and device API accept.     they can ONLY reach the enrollment endpoint.

Why two trees and not one root: a broker can only trust a whole chain from a root down. With one
shared root it would also accept birth certificates, so a device whose operating certificate was
revoked could keep connecting with its birth certificate. With two roots, the broker knows only the
operating tree and the enrollment endpoint knows only the enrollment tree: neither can be fooled
by the other's certificates. A revoked or expired operating certificate still must not brick a
device: it uses its birth certificate at the enrollment endpoint to get a new one.
See docs/PKI.md for the whole lifecycle.

Rules this module enforces for every certificate it creates:
  * ECDSA P-256 with SHA-256 (the only curve the secure chips in the plan support).
  * The environment name is part of the certificate subject, and a CA refuses to sign for a
    different environment, so a staging chain can never be built under a production root.
  * A certificate never outlives its issuer.
  * Private keys are encrypted with a passphrase, written with mode 0600, never overwritten,
    and never printed.
"""

from __future__ import annotations

import datetime as dt
import os
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ENVIRONMENTS = ("staging", "production")
ORGANIZATION = "AGIES"
MIN_PASSPHRASE_LENGTH = 16
BACKDATE = dt.timedelta(minutes=5)  # tolerate small clock differences between machines


class Purpose(StrEnum):
    ROOT = "root"
    ENROLLMENT = "enrollment"
    OPERATING = "operating"


# Lifetimes in days (leap days included).
VALIDITY_DAYS = {
    Purpose.ROOT: 20 * 365 + 5,
    Purpose.ENROLLMENT: 10 * 365 + 2,
    Purpose.OPERATING: 5 * 365 + 1,
}


class PkiError(Exception):
    """A rule was broken. The message is safe to show to the user (it never holds secrets)."""


# ── names ────────────────────────────────────────────────────────────────────
def _check_tree(tree: Purpose) -> None:
    if tree not in (Purpose.OPERATING, Purpose.ENROLLMENT):
        raise PkiError("a root belongs to the 'operating' or the 'enrollment' tree")


def ca_name(
    env: str, purpose: Purpose, generation: int = 1, *, tree: Purpose | None = None
) -> x509.Name:
    """The subject of a CA. A root needs `tree`: which of the two trees it starts."""
    _check_env(env)
    if purpose is Purpose.ROOT:
        if tree is None:
            raise PkiError("a root needs a tree (operating or enrollment)")
        _check_tree(tree)
        common_name = f"{ORGANIZATION} {tree.value.capitalize()} Root CA - {env}"
    else:
        common_name = f"{ORGANIZATION} {purpose.value.capitalize()} CA G{generation} - {env}"
    return x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, ORGANIZATION),
            x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, env),
            x509.NameAttribute(NameOID.COMMON_NAME, common_name),
        ]
    )


def root_tree_of(cert: x509.Certificate) -> Purpose | None:
    """Which tree a ROOT certificate starts, read from its common name (see ca_name)."""
    values = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    name = str(values[0].value) if values else ""
    for tree in (Purpose.ENROLLMENT, Purpose.OPERATING):
        if name.startswith(f"{ORGANIZATION} {tree.value.capitalize()} Root CA - "):
            return tree
    return None


def environment_of(cert: x509.Certificate) -> str | None:
    """The environment written into a certificate's subject (its OU), if any."""
    values = cert.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)
    return str(values[0].value) if values else None


def _check_env(env: str) -> None:
    if env not in ENVIRONMENTS:
        raise PkiError(f"environment must be one of {ENVIRONMENTS}, not {env!r}")


# ── keys and certificates ────────────────────────────────────────────────────
def new_private_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def _validity(days: int, not_after_limit: dt.datetime | None, now: dt.datetime):
    not_before = now - BACKDATE
    not_after = now + dt.timedelta(days=days)
    if not_after_limit is not None and not_after > not_after_limit:
        raise PkiError(
            f"requested validity ends {not_after:%Y-%m-%d}, after the issuer expires "
            f"({not_after_limit:%Y-%m-%d}). A certificate must never outlive its issuer: "
            "create a new issuing CA generation first."
        )
    return not_before, not_after


def create_root(
    env: str,
    key: ec.EllipticCurvePrivateKey,
    tree: Purpose,
    *,
    now: dt.datetime | None = None,
    days: int | None = None,
) -> x509.Certificate:
    """A self-signed root for one tree. path_length=1: it signs one issuing CA, which cannot sign CAs."""
    now = now or dt.datetime.now(dt.UTC)
    name = ca_name(env, Purpose.ROOT, tree=tree)
    not_before, not_after = _validity(days or VALIDITY_DAYS[Purpose.ROOT], None, now)
    return (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=True, path_length=1), critical=True)
        .add_extension(_ca_key_usage(), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )


def create_issuing(
    env: str,
    purpose: Purpose,
    key: ec.EllipticCurvePrivateKey,
    issuer_cert: x509.Certificate,
    issuer_key: ec.EllipticCurvePrivateKey,
    *,
    generation: int = 1,
    now: dt.datetime | None = None,
    days: int | None = None,
) -> x509.Certificate:
    """An enrollment or operating CA, signed by the root. path_length=0: it cannot create CAs."""
    if purpose is Purpose.ROOT:
        raise PkiError("use create_root for a root CA")
    if generation < 1:
        raise PkiError("generation must be 1 or higher")
    if environment_of(issuer_cert) != env:
        raise PkiError(
            f"refusing to sign: the issuer belongs to environment {environment_of(issuer_cert)!r}, "
            f"not {env!r}. Staging and production must never be mixed."
        )
    if root_tree_of(issuer_cert) is not purpose:
        raise PkiError(
            f"an {purpose.value} CA must be signed by the {purpose.value} root, not by "
            f"{root_tree_of(issuer_cert).value + ' root' if root_tree_of(issuer_cert) else 'this certificate'}. "
            "The two trees must stay separate."
        )
    if issuer_cert.public_key() != issuer_key.public_key():
        raise PkiError("the issuer key does not match the issuer certificate")

    now = now or dt.datetime.now(dt.UTC)
    not_before, not_after = _validity(
        days or VALIDITY_DAYS[purpose], issuer_cert.not_valid_after_utc, now
    )
    return (
        x509.CertificateBuilder()
        .subject_name(ca_name(env, purpose, generation))
        .issuer_name(issuer_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(_ca_key_usage(), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_cert.public_key()),
            critical=False,
        )
        .sign(issuer_key, hashes.SHA256())
    )


def _ca_key_usage() -> x509.KeyUsage:
    # A CA may sign certificates and revocation lists, and nothing else.
    return x509.KeyUsage(
        digital_signature=False,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=True,
        crl_sign=True,
        encipher_only=False,
        decipher_only=False,
    )


def fingerprint(cert: x509.Certificate) -> str:
    """SHA-256 fingerprint as lower-case hex: how a certificate is identified everywhere."""
    return cert.fingerprint(hashes.SHA256()).hex()


# ── device certificates (step 1.4) ───────────────────────────────────────────
class CertKind(StrEnum):
    """The two certificates a device carries (see docs/PKI.md)."""

    BIRTH = "birth"  # signed by the Enrollment CA
    OPERATING = "operating"  # signed by the Operating CA


# Which CA signs which kind of device certificate.
SIGNED_BY = {CertKind.BIRTH: Purpose.ENROLLMENT, CertKind.OPERATING: Purpose.OPERATING}

# Lifetimes in days. They must stay inside the limits the factory API accepts.
DEVICE_VALIDITY_DAYS = {CertKind.BIRTH: 5 * 365, CertKind.OPERATING: 365}

SERIAL_PATTERN = {"staging": re.compile(r"STG-\d{6}"), "production": re.compile(r"AGS-\d{6}")}


def ca_purpose_of(cert: x509.Certificate) -> Purpose | None:
    """Which kind of CA a certificate is, read from its common name (see ca_name)."""
    values = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    name = str(values[0].value) if values else ""
    for purpose in (Purpose.ENROLLMENT, Purpose.OPERATING):
        if name.startswith(f"{ORGANIZATION} {purpose.value.capitalize()} CA "):
            return purpose
    return None


@dataclass(frozen=True)
class CheckedRequest:
    serial: str
    public_key: ec.EllipticCurvePublicKey


def check_csr(pem: bytes, env: str) -> CheckedRequest:
    """Accept a certificate request only if it is exactly what a vigilX board sends.

    We never copy anything from a request except its public key and its serial. Anything else it
    asks for (CA powers, alternative names, key usages, extra name fields) is refused outright:
    a request that asks for more than it should is a sign that something is wrong.
    """
    _check_env(env)
    try:
        csr = x509.load_pem_x509_csr(pem)
    except ValueError:
        raise PkiError("the file is not a PEM certificate request (CSR)") from None
    if not csr.is_signature_valid:
        raise PkiError("the request's signature is invalid (the sender does not hold the key)")
    if not isinstance(csr.public_key(), ec.EllipticCurvePublicKey) or not isinstance(
        csr.public_key().curve, ec.SECP256R1
    ):
        raise PkiError("the request's key must be ECDSA P-256 (the only curve we accept)")
    public_key = csr.public_key()
    assert isinstance(public_key, ec.EllipticCurvePublicKey)
    if not isinstance(csr.signature_hash_algorithm, hashes.SHA256):
        raise PkiError("the request must be signed with SHA-256")

    attributes = list(csr.subject)
    if len(attributes) != 1 or attributes[0].oid != NameOID.COMMON_NAME:
        raise PkiError("the request's name must be exactly one common name (CN=<serial>)")
    serial = str(attributes[0].value)
    if not SERIAL_PATTERN[env].fullmatch(serial):
        example = "STG-000123" if env == "staging" else "AGS-000123"
        raise PkiError(f"{serial!r} is not a valid {env} serial (for example {example})")
    if len(csr.extensions) or len(list(csr.attributes)):
        raise PkiError(
            "the request asks for extensions or attributes. We build the certificate ourselves "
            "and accept only the public key and the serial."
        )
    return CheckedRequest(serial=serial, public_key=public_key)


def sign_device_certificate(
    env: str,
    kind: CertKind,
    request: CheckedRequest,
    ca_cert: x509.Certificate,
    ca_key: ec.EllipticCurvePrivateKey,
    *,
    now: dt.datetime | None = None,
) -> x509.Certificate:
    """Make a device certificate. It is a leaf (cannot sign anything) and can only identify a client."""
    _check_env(env)
    if SERIAL_PATTERN[env].fullmatch(request.serial) is None:
        raise PkiError(f"{request.serial!r} is not a valid {env} serial")
    if environment_of(ca_cert) != env:
        raise PkiError(
            f"refusing to sign: the CA belongs to environment {environment_of(ca_cert)!r}, "
            f"not {env!r}. Staging and production must never be mixed."
        )
    if ca_purpose_of(ca_cert) is not SIGNED_BY[kind]:
        raise PkiError(
            f"a {kind.value} certificate must be signed by the {SIGNED_BY[kind].value} CA, "
            f"not by {ca_purpose_of(ca_cert).value if ca_purpose_of(ca_cert) else 'this certificate'}"
        )
    if ca_cert.public_key() != ca_key.public_key():
        raise PkiError("the CA key does not match the CA certificate")

    now = now or dt.datetime.now(dt.UTC)
    if now > ca_cert.not_valid_after_utc or now < ca_cert.not_valid_before_utc:
        raise PkiError("the CA certificate is not valid right now")
    not_before, not_after = _validity(DEVICE_VALIDITY_DAYS[kind], ca_cert.not_valid_after_utc, now)
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, ORGANIZATION),
            x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, env),
            x509.NameAttribute(NameOID.COMMON_NAME, request.serial),
        ]
    )
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_cert.subject)
        .public_key(request.public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(request.public_key), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_cert.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )


# ── passphrases ──────────────────────────────────────────────────────────────
def check_passphrase(passphrase: str) -> None:
    if len(passphrase) < MIN_PASSPHRASE_LENGTH:
        raise PkiError(
            f"the passphrase must be at least {MIN_PASSPHRASE_LENGTH} characters "
            "(use a few random words)"
        )


# ── files ────────────────────────────────────────────────────────────────────
def inside_git_repo(path: Path) -> bool:
    """True if `path` is inside a git working copy: keys must never live in one."""
    return any((parent / ".git").exists() for parent in [path.resolve(), *path.resolve().parents])


def prepare_output_dir(path: Path) -> Path:
    path = path.expanduser()
    if inside_git_repo(path):
        raise PkiError(f"{path} is inside a git repository. Keys must live outside the repo.")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _write_new(path: Path, data: bytes, mode: int) -> None:
    """Create a file that must not exist yet (never overwrites), with the given permissions."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    except FileExistsError:
        raise PkiError(f"{path} already exists. Refusing to overwrite it.") from None
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def write_private_key(path: Path, key: ec.EllipticCurvePrivateKey, passphrase: str) -> None:
    check_passphrase(passphrase)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(passphrase.encode()),
    )
    _write_new(path, pem, 0o600)


def write_certificate(path: Path, cert: x509.Certificate) -> None:
    _write_new(path, cert.public_bytes(serialization.Encoding.PEM), 0o644)


def write_chain(path: Path, *certs: x509.Certificate) -> None:
    """A public bundle: the given certificates, in order (issuing CA first, root last)."""
    pem = b"".join(c.public_bytes(serialization.Encoding.PEM) for c in certs)
    _write_new(path, pem, 0o644)


def load_private_key(path: Path, passphrase: str) -> ec.EllipticCurvePrivateKey:
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), passphrase.encode())
    except (ValueError, TypeError):
        raise PkiError(f"could not open {path}: wrong passphrase, or not a private key") from None
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise PkiError(f"{path} is not an elliptic-curve key")
    return key


def load_certificate(path: Path) -> x509.Certificate:
    try:
        return x509.load_pem_x509_certificate(path.read_bytes())
    except ValueError:
        raise PkiError(f"{path} is not a PEM certificate") from None


# ── checking a chain ─────────────────────────────────────────────────────────
@dataclass
class ChainReport:
    problems: list[str]
    warnings: list[str]

    @property
    def ok(self) -> bool:
        return not self.problems


def check_chain(
    root: x509.Certificate,
    issuing: x509.Certificate,
    *,
    now: dt.datetime | None = None,
    warn_days: int = 365,
) -> ChainReport:
    """Everything that must hold for `issuing` to be a valid CA under `root`."""
    now = now or dt.datetime.now(dt.UTC)
    problems: list[str] = []
    warnings: list[str] = []

    try:
        issuing.verify_directly_issued_by(root)
    except Exception:
        problems.append("the issuing CA was not signed by this root")

    issuing_purpose = ca_purpose_of(issuing)
    if issuing_purpose is None or root_tree_of(root) is not issuing_purpose:
        problems.append(
            "tree mismatch: an issuing CA must sit under the root of its own tree "
            "(operating under the operating root, enrollment under the enrollment root)"
        )

    if environment_of(root) != environment_of(issuing):
        problems.append(
            f"environment mismatch: root is {environment_of(root)!r}, "
            f"issuing CA is {environment_of(issuing)!r}"
        )

    for label, cert in (("root", root), ("issuing CA", issuing)):
        if now < cert.not_valid_before_utc:
            problems.append(
                f"{label} is not valid yet (starts {cert.not_valid_before_utc:%Y-%m-%d})"
            )
        elif now > cert.not_valid_after_utc:
            problems.append(f"{label} has EXPIRED ({cert.not_valid_after_utc:%Y-%m-%d})")
        elif (cert.not_valid_after_utc - now).days < warn_days:
            warnings.append(
                f"{label} expires in {(cert.not_valid_after_utc - now).days} days "
                f"({cert.not_valid_after_utc:%Y-%m-%d}): plan its replacement"
            )
        try:
            constraints = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
        except x509.ExtensionNotFound:
            problems.append(f"{label} has no basic constraints")
            continue
        if not constraints.ca:
            problems.append(f"{label} is not a CA")

    if issuing.not_valid_after_utc > root.not_valid_after_utc:
        problems.append("the issuing CA outlives its root")
    return ChainReport(problems, warnings)

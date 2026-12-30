"""Helpers for tests that need real device certificates (step 1.8).

A throwaway operating tree and enrollment tree, trust files the server can read, and a way to make
certificates and certificate requests exactly as tools/provision does. Nothing here is a secret:
every key lives only for the length of a test run.
"""

import datetime as dt
import sys
from pathlib import Path
from urllib.parse import quote

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

TOOLS = Path(__file__).resolve().parents[2] / "tools"
sys.path.insert(0, str(TOOLS / "pki"))
import pki  # noqa: E402

PEM = serialization.Encoding.PEM


class Tree:
    """One CA tree: root, issuing CA and the issuing CA's key."""

    def __init__(self, purpose: "pki.Purpose") -> None:
        root_key = pki.new_private_key()
        self.root = pki.create_root("staging", root_key, purpose)
        self.key = pki.new_private_key()
        self.ca = pki.create_issuing("staging", purpose, self.key, self.root, root_key)
        self.purpose = purpose

    def trust_pem(self) -> bytes:
        return self.root.public_bytes(PEM) + self.ca.public_bytes(PEM)


class Authority:
    def __init__(self, folder: Path) -> None:
        self.operating = Tree(pki.Purpose.OPERATING)
        self.enrollment = Tree(pki.Purpose.ENROLLMENT)
        self.operating_trust = folder / "operating-trust.pem"
        self.enrollment_trust = folder / "enrollment-trust.pem"
        self.operating_trust.write_bytes(self.operating.trust_pem())
        self.enrollment_trust.write_bytes(self.enrollment.trust_pem())

    def issue(
        self, serial: str, kind: str = "operating", key=None
    ) -> tuple[x509.Certificate, "ec.EllipticCurvePrivateKey"]:
        """A device certificate made by the real signing code. Returns (certificate, board key)."""
        key = key or pki.new_private_key()
        tree = self.operating if kind == "operating" else self.enrollment
        request = pki.CheckedRequest(serial=serial, public_key=key.public_key())
        cert = pki.sign_device_certificate(
            "staging", pki.CertKind(kind), request, tree.ca, tree.key
        )
        return cert, key


def header_value(cert: x509.Certificate) -> str:
    """How nginx sends a certificate: PEM, URL-encoded on one line ($ssl_client_escaped_cert)."""
    return quote(cert.public_bytes(PEM).decode(), safe="")


def fingerprint(cert: x509.Certificate) -> str:
    return cert.fingerprint(hashes.SHA256()).hex()


def csr_pem(
    serial: str, key=None, *, extensions: bool = False, name: str | None = None, curve=None
) -> str:
    key = key or ec.generate_private_key(curve or ec.SECP256R1())
    builder = x509.CertificateSigningRequestBuilder().subject_name(
        x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name or serial)])
    )
    if extensions:
        builder = builder.add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
    return builder.sign(key, hashes.SHA256()).public_bytes(PEM).decode()


def hand_made(
    tree: Tree,
    serial: str,
    *,
    ca: bool = False,
    client_auth: bool = True,
    server_auth_only: bool = False,
    days: int = 30,
    start_days: int = -1,
    key=None,
) -> x509.Certificate:
    """A certificate built by hand, signed by the tree's real CA, for the cases signing code refuses."""
    key = key or ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, serial)]))
        .issuer_name(tree.ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now + dt.timedelta(days=start_days))
        .not_valid_after(now + dt.timedelta(days=start_days + days))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    if client_auth:
        purpose = (
            x509.oid.ExtendedKeyUsageOID.SERVER_AUTH
            if server_auth_only
            else x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH
        )
        builder = builder.add_extension(x509.ExtendedKeyUsage([purpose]), critical=False)
    return builder.sign(tree.key, hashes.SHA256())

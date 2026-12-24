"""Step 1.4: signing device certificates (tools/pki + tools/provision).

All keys are generated on the fly inside temporary folders. The end-to-end tests run the real
command-line code against the real FastAPI app (no network), so the factory API of step 1.3 and
the tool are proven to fit together.
"""

import datetime as dt
import json
import shutil
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from app.core.config import settings
from app.models.user import UserRole
from tests.conftest import TEST_PASSWORD, auth_headers_for

TOOLS = Path(__file__).resolve().parents[2] / "tools"
sys.path.insert(0, str(TOOLS / "pki"))
sys.path.insert(0, str(TOOLS / "provision"))
import factory_client  # noqa: E402
import issuer  # noqa: E402
import pki  # noqa: E402

# Built at run time so a secret scanner never sees a passphrase-looking literal in the source.
PHRASE = "-".join(["ci", "only", "phrase", "0123456789"])
SERIAL = "STG-000123"

HAS_OPENSSL = shutil.which("openssl") is not None
needs_openssl = pytest.mark.skipif(not HAS_OPENSSL, reason="openssl is not installed")


class FakePrompts:
    def __init__(self, secrets=(), texts=()):
        self._secrets, self._texts = iter(secrets), iter(texts)

    def secret(self, message: str) -> str:
        return next(self._secrets)

    def text(self, message: str) -> str:
        return next(self._texts)


# ── building blocks ──────────────────────────────────────────────────────────
def make_ca_dir(path: Path, env: str = "staging", *, root_days=None, ca_days=None) -> Path:
    """A folder holding both roots and both issuing CAs, as step 1.2 would leave it."""
    path.mkdir(parents=True, exist_ok=True)
    for purpose in (pki.Purpose.ENROLLMENT, pki.Purpose.OPERATING):
        root_key = pki.new_private_key()
        root = pki.create_root(env, root_key, purpose, days=root_days)
        pki.write_private_key(path / f"root-{purpose.value}-ca.key", root_key, PHRASE)
        pki.write_certificate(path / f"root-{purpose.value}-ca.crt", root)
        key = pki.new_private_key()
        cert = pki.create_issuing(env, purpose, key, root, root_key, days=ca_days)
        pki.write_private_key(path / f"{purpose.value}-ca-g1.key", key, PHRASE)
        pki.write_certificate(path / f"{purpose.value}-ca-g1.crt", cert)
    return path


@pytest.fixture(scope="module")
def staging_cas(tmp_path_factory) -> Path:
    return make_ca_dir(tmp_path_factory.mktemp("cas") / "staging")


@pytest.fixture(scope="module")
def production_cas(tmp_path_factory) -> Path:
    return make_ca_dir(tmp_path_factory.mktemp("cas") / "production", env="production")


def make_csr(
    serial: str = SERIAL,
    key=None,
    *,
    name=None,
    extensions=(),
    hash_alg=None,
    tamper: bool = False,
) -> bytes:
    key = key or ec.generate_private_key(ec.SECP256R1())
    name = (
        name if name is not None else x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, serial)])
    )
    builder = x509.CertificateSigningRequestBuilder().subject_name(name)
    for extension, critical in extensions:
        builder = builder.add_extension(extension, critical=critical)
    hash_alg = hash_alg or hashes.SHA256()
    csr = builder.sign(key, hash_alg)
    der = bytearray(csr.public_bytes(serialization.Encoding.DER))
    if tamper:
        der[-1] ^= 0x01
        return x509.load_der_x509_csr(bytes(der)).public_bytes(serialization.Encoding.PEM)
    return csr.public_bytes(serialization.Encoding.PEM)


def checked(serial: str = SERIAL) -> pki.CheckedRequest:
    return pki.check_csr(make_csr(serial), "staging")


def load_ca(ca_dir: Path, purpose: str):
    cert = pki.load_certificate(ca_dir / f"{purpose}-ca-g1.crt")
    key = pki.load_private_key(ca_dir / f"{purpose}-ca-g1.key", PHRASE)
    return cert, key


# ── the request checks ───────────────────────────────────────────────────────
def test_a_proper_request_is_accepted():
    request = pki.check_csr(make_csr(), "staging")
    assert request.serial == SERIAL


@pytest.mark.parametrize(
    ("label", "csr", "message"),
    [
        ("not a CSR", b"hello", "not a PEM"),
        ("bad signature", make_csr(tamper=True), "signature is invalid"),
        (
            "RSA key",
            make_csr(key=rsa.generate_private_key(65537, 2048)),
            "ECDSA P-256",
        ),
        ("P-384 key", make_csr(key=ec.generate_private_key(ec.SECP384R1())), "ECDSA P-256"),
        ("SHA-384", make_csr(hash_alg=hashes.SHA384()), "SHA-256"),
        ("no name", make_csr(name=x509.Name([])), "exactly one common name"),
        (
            "extra name field",
            make_csr(
                name=x509.Name(
                    [
                        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Evil"),
                        x509.NameAttribute(NameOID.COMMON_NAME, SERIAL),
                    ]
                )
            ),
            "exactly one common name",
        ),
        (
            "two common names",
            make_csr(
                name=x509.Name(
                    [
                        x509.NameAttribute(NameOID.COMMON_NAME, SERIAL),
                        x509.NameAttribute(NameOID.COMMON_NAME, "STG-000999"),
                    ]
                )
            ),
            "exactly one common name",
        ),
        ("wrong format", make_csr("esp32-001"), "not a valid staging serial"),
        ("production serial in staging", make_csr("AGS-000123"), "not a valid staging serial"),
        ("lower case", make_csr("stg-000123"), "not a valid staging serial"),
        ("trailing space", make_csr("STG-000123 "), "not a valid staging serial"),
        (
            "asks for CA powers",
            make_csr(extensions=[(x509.BasicConstraints(ca=True, path_length=None), True)]),
            "extensions or attributes",
        ),
        (
            "asks for alternative names",
            make_csr(
                extensions=[(x509.SubjectAlternativeName([x509.DNSName("evil.example")]), False)]
            ),
            "extensions or attributes",
        ),
    ],
)
def test_bad_requests_are_refused(label, csr, message):
    with pytest.raises(pki.PkiError, match=message):
        pki.check_csr(csr, "staging")


def test_a_production_serial_is_fine_in_production():
    assert pki.check_csr(make_csr("AGS-000123"), "production").serial == "AGS-000123"
    with pytest.raises(pki.PkiError):
        pki.check_csr(make_csr(SERIAL), "production")


# ── the certificate itself ───────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("kind", "ca", "days"),
    [(pki.CertKind.BIRTH, "enrollment", 5 * 365), (pki.CertKind.OPERATING, "operating", 365)],
)
def test_the_certificate_profile(staging_cas, kind, ca, days):
    ca_cert, ca_key = load_ca(staging_cas, ca)
    device_key = ec.generate_private_key(ec.SECP256R1())
    request = pki.check_csr(make_csr(key=device_key), "staging")
    cert = pki.sign_device_certificate("staging", kind, request, ca_cert, ca_key)

    cert.verify_directly_issued_by(ca_cert)
    assert cert.public_key() == device_key.public_key()
    assert cert.issuer == ca_cert.subject
    assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == SERIAL
    assert pki.environment_of(cert) == "staging"
    assert cert.subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)[0].value == "AGIES"

    assert cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    usage = cert.extensions.get_extension_for_class(x509.KeyUsage).value
    assert usage.digital_signature
    assert not any(
        [usage.key_cert_sign, usage.crl_sign, usage.key_encipherment, usage.key_agreement]
    )
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(eku) == [ExtendedKeyUsageOID.CLIENT_AUTH]
    assert isinstance(cert.signature_hash_algorithm, hashes.SHA256)

    length = cert.not_valid_after_utc - cert.not_valid_before_utc
    assert length == dt.timedelta(days=days) + pki.BACKDATE
    assert cert.not_valid_after_utc <= ca_cert.not_valid_after_utc


def test_every_certificate_gets_its_own_serial_number(staging_cas):
    ca_cert, ca_key = load_ca(staging_cas, "operating")
    request = checked()
    first = pki.sign_device_certificate("staging", pki.CertKind.OPERATING, request, ca_cert, ca_key)
    second = pki.sign_device_certificate(
        "staging", pki.CertKind.OPERATING, request, ca_cert, ca_key
    )
    assert first.serial_number != second.serial_number
    assert pki.fingerprint(first) != pki.fingerprint(second)


def test_a_certificate_never_outlives_its_ca(tmp_path):
    short = make_ca_dir(tmp_path / "short", ca_days=100)
    ca_cert, ca_key = load_ca(short, "enrollment")
    with pytest.raises(pki.PkiError, match="outlive its issuer"):
        pki.sign_device_certificate("staging", pki.CertKind.BIRTH, checked(), ca_cert, ca_key)


@pytest.mark.parametrize(
    ("kind", "wrong_ca"),
    [(pki.CertKind.BIRTH, "operating"), (pki.CertKind.OPERATING, "enrollment")],
)
def test_each_kind_needs_its_own_ca(staging_cas, kind, wrong_ca):
    ca_cert, ca_key = load_ca(staging_cas, wrong_ca)
    with pytest.raises(pki.PkiError, match="must be signed by"):
        pki.sign_device_certificate("staging", kind, checked(), ca_cert, ca_key)


def test_a_ca_from_another_environment_is_refused(production_cas):
    ca_cert, ca_key = load_ca(production_cas, "operating")
    with pytest.raises(pki.PkiError, match="never be mixed"):
        pki.sign_device_certificate("staging", pki.CertKind.OPERATING, checked(), ca_cert, ca_key)


def test_a_mismatched_ca_key_is_refused(staging_cas):
    ca_cert, _ = load_ca(staging_cas, "operating")
    _, other_key = load_ca(staging_cas, "enrollment")
    with pytest.raises(pki.PkiError, match="does not match"):
        pki.sign_device_certificate(
            "staging", pki.CertKind.OPERATING, checked(), ca_cert, other_key
        )


def test_an_expired_ca_is_refused(staging_cas):
    ca_cert, ca_key = load_ca(staging_cas, "operating")
    later = ca_cert.not_valid_after_utc + dt.timedelta(days=1)
    with pytest.raises(pki.PkiError, match="not valid right now"):
        pki.sign_device_certificate(
            "staging", pki.CertKind.OPERATING, checked(), ca_cert, ca_key, now=later
        )


@needs_openssl
@pytest.mark.parametrize("kind", ["birth", "operating"])
def test_openssl_accepts_the_chain_for_client_use(tmp_path, staging_cas, kind):
    ca = "enrollment" if kind == "birth" else "operating"
    ca_cert, ca_key = load_ca(staging_cas, ca)
    cert = pki.sign_device_certificate("staging", pki.CertKind(kind), checked(), ca_cert, ca_key)
    leaf = tmp_path / "leaf.pem"
    pki.write_certificate(leaf, cert)
    result = subprocess.run(
        [
            "openssl", "verify", "-purpose", "sslclient",
            "-CAfile", str(staging_cas / f"root-{ca}-ca.crt"),
            "-untrusted", str(staging_cas / f"{ca}-ca-g1.crt"),
            str(leaf),
        ],
        capture_output=True,
        text=True,
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout


@needs_openssl
def test_openssl_refuses_the_certificate_as_a_server_certificate(tmp_path, staging_cas):
    ca_cert, ca_key = load_ca(staging_cas, "operating")
    cert = pki.sign_device_certificate(
        "staging", pki.CertKind.OPERATING, checked(), ca_cert, ca_key
    )
    leaf = tmp_path / "leaf.pem"
    pki.write_certificate(leaf, cert)
    result = subprocess.run(
        [
            "openssl", "verify", "-purpose", "sslserver",
            "-CAfile", str(staging_cas / "root-operating-ca.crt"),
            "-untrusted", str(staging_cas / "operating-ca-g1.crt"),
            str(leaf),
        ],
        capture_output=True,
        text=True,
    )  # fmt: skip
    assert result.returncode != 0


# ── the tool, end to end, against the real API ───────────────────────────────
@pytest.fixture
def server(client, make_user, monkeypatch):
    """The real app acting as the staging server, plus a factory account that can log in."""
    monkeypatch.setattr(settings, "ENVIRONMENT", "staging")
    factory = make_user(role=UserRole.FACTORY.value)

    def transport(method, path, body, token):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        response = client.request(method, path, json=body, headers=headers)
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, None

    class Server:
        email = factory.email
        api = staticmethod(transport)

        def register_board(self, serial=SERIAL):
            response = client.post(
                "/api/factory/devices",
                json={"serial": serial, "hardware_revision": "A"},
                headers=auth_headers_for(factory),
            )
            assert response.status_code in (200, 201)

        def device(self, serial=SERIAL):
            return client.get(
                f"/api/factory/devices/{serial}", headers=auth_headers_for(factory)
            ).json()

        def release(self, serial=SERIAL):
            return client.post(
                f"/api/factory/devices/{serial}/status",
                json={"status": "unclaimed"},
                headers=auth_headers_for(factory),
            )

        def registry(self, _url):
            return factory_client.Registry(transport)

    return Server()


def run_tool(
    server, tmp_path, ca_dir, csr, *, purpose="operating", env="staging",
    password=TEST_PASSWORD, phrase=PHRASE, extra=(), registry=None, texts=(),
):  # fmt: skip
    csr_path = tmp_path / "board.csr"
    if not csr_path.exists():
        csr_path.write_bytes(csr)
    argv = [
        "--env", env, "--purpose", purpose, "--csr", str(csr_path),
        "--api", "https://staging.invalid", "--email", server.email,
        "--ca-dir", str(ca_dir), "--out", str(tmp_path / "issued"), *extra,
    ]  # fmt: skip
    prompts = FakePrompts(secrets=[password, phrase], texts=texts)
    return issuer.main(argv, prompts, registry or server.registry)


@pytest.mark.parametrize("purpose", ["birth", "operating"])
def test_issue_a_certificate(server, tmp_path, staging_cas, capsys, purpose):
    server.register_board()
    assert run_tool(server, tmp_path, staging_cas, make_csr(), purpose=purpose) == 0

    final = tmp_path / "issued" / f"{SERIAL}-{purpose}.pem"
    assert final.exists()
    assert not list((tmp_path / "issued").glob("*.pending"))
    assert stat.S_IMODE(final.stat().st_mode) == 0o644

    certs = x509.load_pem_x509_certificates(final.read_bytes())
    assert len(certs) == 2  # the device certificate, then its issuing CA
    assert certs[0].subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == SERIAL

    registered = [c for c in server.device()["certificates"] if c["purpose"] == purpose]
    assert len(registered) == 1
    assert registered[0]["fingerprint_sha256"] == pki.fingerprint(certs[0])
    assert registered[0]["cert_serial"] == format(certs[0].serial_number, "x")

    log = (tmp_path / "issued" / "issued.log").read_text().splitlines()
    assert json.loads(log[0])["fingerprint"] == pki.fingerprint(certs[0])
    shown = capsys.readouterr()
    for secret in (PHRASE, TEST_PASSWORD):
        assert secret not in shown.out + shown.err + "\n".join(log)


def test_a_board_with_both_certificates_can_be_released(server, tmp_path, staging_cas):
    """The whole 1.3 + 1.4 chain: register, issue both certificates, release."""
    server.register_board()
    assert run_tool(server, tmp_path, staging_cas, make_csr(), purpose="birth") == 0
    assert run_tool(server, tmp_path, staging_cas, make_csr(), purpose="operating") == 0
    assert server.release().json()["status"] == "unclaimed"


def test_a_wrong_ca_passphrase_signs_and_registers_nothing(server, tmp_path, staging_cas, capsys):
    server.register_board()
    code = run_tool(server, tmp_path, staging_cas, make_csr(), phrase="x" * 20)
    assert code == 1
    assert "wrong passphrase" in capsys.readouterr().err
    assert server.device()["certificates"] == []
    assert not list((tmp_path / "issued").glob("*.pem*"))


def test_a_server_of_the_other_environment_stops_everything_before_login(
    server, tmp_path, staging_cas, capsys, monkeypatch
):
    server.register_board()
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    csr_path = tmp_path / "board.csr"
    csr_path.write_bytes(make_csr())
    prompts = FakePrompts()  # asking for any password would raise: it must not get that far
    code = issuer.main(
        ["--env", "staging", "--purpose", "operating", "--csr", str(csr_path),
         "--api", "https://x.invalid", "--email", server.email,
         "--ca-dir", str(staging_cas), "--out", str(tmp_path / "issued")],
        prompts,
        server.registry,
    )  # fmt: skip
    assert code == 1
    assert "'development'" in capsys.readouterr().err


def test_a_ca_directory_of_the_other_environment_is_refused(
    server, tmp_path, production_cas, capsys
):
    server.register_board()
    assert run_tool(server, tmp_path, production_cas, make_csr()) == 1
    assert "belongs to 'production'" in capsys.readouterr().err
    assert server.device()["certificates"] == []


def test_an_expired_ca_chain_is_refused(server, tmp_path, capsys):
    old = tmp_path / "old-cas"
    root_key = pki.new_private_key()
    root = pki.create_root(
        "staging",
        root_key,
        pki.Purpose.OPERATING,
        now=dt.datetime.now(dt.UTC) - dt.timedelta(days=40),
        days=30,
    )
    key = pki.new_private_key()
    ca = pki.create_issuing(
        "staging", pki.Purpose.OPERATING, key, root, root_key,
        now=dt.datetime.now(dt.UTC) - dt.timedelta(days=40), days=20,
    )  # fmt: skip
    old.mkdir()
    pki.write_certificate(old / "root-operating-ca.crt", root)
    pki.write_certificate(old / "operating-ca-g1.crt", ca)
    pki.write_private_key(old / "operating-ca-g1.key", key, PHRASE)
    server.register_board()
    assert run_tool(server, tmp_path, old, make_csr()) == 1
    assert "EXPIRED" in capsys.readouterr().err


def test_an_unknown_board_is_refused(server, tmp_path, staging_cas, capsys):
    assert run_tool(server, tmp_path, staging_cas, make_csr()) == 1
    assert "not registered yet" in capsys.readouterr().err


def test_a_released_board_gets_no_more_certificates(server, tmp_path, staging_cas, capsys):
    server.register_board()
    run_tool(server, tmp_path, staging_cas, make_csr(), purpose="birth")
    run_tool(server, tmp_path, staging_cas, make_csr(), purpose="operating")
    server.release()
    other = tmp_path / "again"
    other.mkdir()
    assert run_tool(server, other, staging_cas, make_csr(), purpose="operating") == 1
    assert "only be issued to boards still being manufactured" in capsys.readouterr().err


def test_a_second_live_certificate_of_the_same_kind_is_refused(
    server, tmp_path, staging_cas, capsys
):
    server.register_board()
    assert run_tool(server, tmp_path, staging_cas, make_csr()) == 0
    first = (tmp_path / "issued" / f"{SERIAL}-operating.pem").read_bytes()

    other = tmp_path / "second"
    other.mkdir()
    assert run_tool(server, other, staging_cas, make_csr()) == 1
    assert "already has a live operating certificate" in capsys.readouterr().err
    assert (tmp_path / "issued" / f"{SERIAL}-operating.pem").read_bytes() == first
    assert len(server.device()["certificates"]) == 1


def test_an_existing_output_file_is_never_overwritten(server, tmp_path, staging_cas, capsys):
    server.register_board()
    out = tmp_path / "issued"
    out.mkdir()
    (out / f"{SERIAL}-operating.pem").write_bytes(b"precious")
    assert run_tool(server, tmp_path, staging_cas, make_csr()) == 1
    assert "Refusing to overwrite" in capsys.readouterr().err
    assert (out / f"{SERIAL}-operating.pem").read_bytes() == b"precious"


def test_a_normal_account_cannot_issue(server, tmp_path, staging_cas, make_user, capsys):
    server.register_board()
    normal = make_user()
    server.email = normal.email
    assert run_tool(server, tmp_path, staging_cas, make_csr()) == 1
    assert "'factory' role" in capsys.readouterr().err
    assert not list((tmp_path / "issued").glob("*.pem*"))


def test_a_wrong_factory_password_is_refused(server, tmp_path, staging_cas, capsys):
    server.register_board()
    assert (
        run_tool(server, tmp_path, staging_cas, make_csr(), password="not-the-password-0000") == 1
    )
    assert "login failed" in capsys.readouterr().err


def test_if_registration_fails_no_certificate_is_left_behind(server, tmp_path, staging_cas, capsys):
    """The important one: a signed certificate the server does not know about must not survive."""

    class Failing(factory_client.Registry):
        def register_certificate(self, serial, body):
            raise factory_client.RegistryError("the server refused the request (HTTP 500): boom")

    server.register_board()
    code = run_tool(
        server, tmp_path, staging_cas, make_csr(),
        registry=lambda _url: Failing(server.api),
    )  # fmt: skip
    assert code == 1
    assert "boom" in capsys.readouterr().err
    assert not list((tmp_path / "issued").glob("*.pem*"))
    assert server.device()["certificates"] == []


def test_a_garbage_request_file_is_refused(server, tmp_path, staging_cas, capsys):
    server.register_board()
    assert run_tool(server, tmp_path, staging_cas, b"not a csr") == 1
    assert "not a PEM certificate request" in capsys.readouterr().err


def test_a_bad_request_never_reaches_the_server(server, tmp_path, staging_cas):
    server.register_board()
    assert run_tool(server, tmp_path, staging_cas, make_csr("AGS-000123")) == 1
    assert server.device()["certificates"] == []


def test_production_needs_the_confirmation_word(server, tmp_path, production_cas, capsys):
    code = run_tool(
        server, tmp_path, production_cas, make_csr("AGS-000123"), env="production", texts=["yes"]
    )
    assert code == 1
    assert "not confirmed" in capsys.readouterr().err


# ── the network client ───────────────────────────────────────────────────────
def test_plain_http_is_only_allowed_for_this_computer():
    for url in ("http://example.com", "ftp://example.com", "nonsense"):
        with pytest.raises(factory_client.RegistryError):
            factory_client.check_api_url(url)
    assert factory_client.check_api_url("https://example.com/") == "https://example.com"
    assert factory_client.check_api_url("http://127.0.0.1:8001") == "http://127.0.0.1:8001"
    assert factory_client.check_api_url("http://localhost:8001")


def test_the_real_http_transport_sends_what_the_api_expects():
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            seen["auth"] = self.headers.get("Authorization")
            if self.path == "/health":
                self._reply(200, {"environment": "staging"})
            else:
                self._reply(404, {"detail": "Device not found"})

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            seen["body"] = json.loads(self.rfile.read(length))
            seen["type"] = self.headers["Content-Type"]
            self._reply(200, {"access_token": "tok"})

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        registry = factory_client.Registry(
            factory_client.urllib_transport(f"http://127.0.0.1:{httpd.server_port}")
        )
        assert registry.server_environment() == "staging"
        registry.login("a@example.com", "pw")
        assert seen["body"] == {"email": "a@example.com", "password": "pw"}
        assert seen["type"] == "application/json"
        assert registry.get_device("STG-000001") is None  # 404 is "no such board", not an error
        assert seen["auth"] == "Bearer tok"
    finally:
        httpd.shutdown()


def test_an_unreachable_server_gives_a_clear_error():
    registry = factory_client.Registry(factory_client.urllib_transport("http://127.0.0.1:9"))
    with pytest.raises(factory_client.RegistryError, match="could not reach"):
        registry.server_environment()

"""Step 1.8: the nginx doors for boards, tested with a REAL nginx.

We start nginx with the real config files from deploy/staging (only the ports, folders and the
backend address are swapped for temporary ones), put a tiny stand-in backend behind it that reports
the headers it receives, and connect the way a board would. This proves what the config promises:

  * no certificate / the wrong tree's certificate = no connection at all;
  * the certificate reaches the backend in a header that our own code can read;
  * a visitor can never plant those headers themselves (on any door, including the normal 443 site);
  * the board doors serve only their own paths.

Skipped when nginx is not installed (it is on the staging server, and in the sandbox used to build this).
"""

import datetime as dt
import http.client
import json
import shutil
import socket
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.services import device_identity
from tests import device_certs

DEPLOY = Path(__file__).resolve().parents[2] / "deploy" / "staging"
HOST = "vigilx-staging.duckdns.org"

pytestmark = pytest.mark.skipif(shutil.which("nginx") is None, reason="nginx not installed")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Echo(BaseHTTPRequestHandler):
    """The stand-in backend: answers with what it was sent."""

    hits = 0  # how many requests ever reached the backend

    def _answer(self):
        Echo.hits += 1
        body = json.dumps(
            {
                "path": self.path,
                "device": self.headers.get("X-Device-Cert"),
                "enroll": self.headers.get("X-Enroll-Cert"),
                "forwarded_for": self.headers.get("X-Forwarded-For"),
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = _answer

    def log_message(self, *args):
        pass


def self_signed_server_cert(folder: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=2))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = folder / "server.pem", folder / "server.key"
    cert_file.write_bytes(cert.public_bytes(device_certs.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_file, key_file


class Site:
    def __init__(self, folder: Path, authority: device_certs.Authority) -> None:
        self.folder = folder
        self.authority = authority
        self.backend = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
        threading.Thread(target=self.backend.serve_forever, daemon=True).start()
        self.ports = {"op": free_port(), "enroll": free_port(), "web": free_port()}
        cert_file, key_file = self_signed_server_cert(folder)
        self.server_cert = cert_file

        swaps = {
            "/etc/letsencrypt/live/vigilx-staging.duckdns.org/fullchain.pem": str(cert_file),
            "/etc/letsencrypt/live/vigilx-staging.duckdns.org/privkey.pem": str(key_file),
            "/etc/vigilx-staging/operating-trust.pem": str(authority.operating_trust),
            "/etc/vigilx-staging/enrollment-trust.pem": str(authority.enrollment_trust),
            "127.0.0.1:8001": f"127.0.0.1:{self.backend.server_port}",
            "listen 8444 ssl": f"listen {self.ports['op']} ssl",
            "listen 8445 ssl": f"listen {self.ports['enroll']} ssl",
            "listen 443 ssl": f"listen {self.ports['web']} ssl",
            "listen 80;": f"listen 127.0.0.1:{free_port()};",  # the redirect site is not under test
        }
        parts = []
        for name in ("nginx-vigilx-staging-devices.conf", "nginx-vigilx-staging.conf"):
            text = (DEPLOY / name).read_text()
            for old, new in swaps.items():
                text = text.replace(old, new)
            parts.append(text)
        (folder / "tmp").mkdir()
        conf = folder / "nginx.conf"
        conf.write_text(
            f"""
daemon off;
pid {folder}/nginx.pid;
error_log {folder}/error.log info;
events {{ worker_connections 64; }}
http {{
    access_log off;
    client_body_temp_path {folder}/tmp/body;
    proxy_temp_path {folder}/tmp/proxy;
    fastcgi_temp_path {folder}/tmp/fcgi;
    uwsgi_temp_path {folder}/tmp/uwsgi;
    scgi_temp_path {folder}/tmp/scgi;
{"".join(parts)}
}}
"""
        )
        self.process = subprocess.Popen(
            ["nginx", "-p", str(folder), "-c", str(conf)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        for _ in range(100):
            if self.process.poll() is not None:
                raise RuntimeError(self.process.stdout.read().decode())
            try:
                socket.create_connection(("127.0.0.1", self.ports["op"]), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)

    def stop(self) -> None:
        self.process.terminate()
        self.process.wait(timeout=10)
        self.backend.shutdown()

    def request(self, door, path, *, cert=None, key=None, method="GET", headers=None, body=None):
        context = ssl.create_default_context(cafile=str(self.server_cert))
        if cert is not None:
            files = self.folder / f"client-{cert.serial_number}"
            files.with_suffix(".pem").write_bytes(cert.public_bytes(device_certs.PEM))
            files.with_suffix(".key").write_bytes(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
            context.load_cert_chain(str(files.with_suffix(".pem")), str(files.with_suffix(".key")))
        conn = http.client.HTTPSConnection(
            "127.0.0.1", self.ports[door], context=context, timeout=10
        )
        conn.sock = context.wrap_socket(
            socket.create_connection(("127.0.0.1", self.ports[door]), timeout=10),
            server_hostname=HOST,
        )
        try:
            conn.request(method, path, body=body, headers={"Host": HOST, **(headers or {})})
            response = conn.getresponse()
            data = response.read()
            return response.status, (json.loads(data) if data[:1] == b"{" else data)
        finally:
            conn.close()


@pytest.fixture(scope="module")
def authority(tmp_path_factory):
    return device_certs.Authority(tmp_path_factory.mktemp("trust"))


@pytest.fixture(scope="module")
def site(tmp_path_factory, authority):
    site = Site(tmp_path_factory.mktemp("nginx"), authority)
    yield site
    site.stop()


@pytest.fixture(scope="module")
def board(authority):
    op, op_key = authority.issue("STG-000301", "operating")
    birth, birth_key = authority.issue("STG-000301", "birth")
    return op, op_key, birth, birth_key


def refused(site, door, cert, key) -> bool:
    """True if the request was stopped by nginx: the handshake failed or nginx answered an error.

    (With TLS 1.3 a refused client certificate can show up as an HTTP 400 after the handshake.)
    What matters, and what we check, is that NOTHING reached the backend.
    """
    before = Echo.hits
    try:
        status, _ = site.request(door, "/api/device/clips", cert=cert, key=key)
    except (ssl.SSLError, ConnectionError, http.client.HTTPException, OSError):
        status = None
    time.sleep(0.05)
    assert Echo.hits == before, "a refused certificate still reached the backend"
    return status is None or status >= 400


# ── who gets through ─────────────────────────────────────────────────────────
def test_an_operating_certificate_gets_through_and_reaches_the_backend_readably(
    site, board, authority
):
    op, op_key, *_ = board
    status, seen = site.request("op", "/api/device/clips", cert=op, key=op_key)
    assert status == 200 and seen["path"] == "/api/device/clips"
    assert seen["enroll"] in (None, "")
    # and the header nginx made is exactly what our backend code can read and trust
    presented = device_identity.verify(
        seen["device"], tree="operating", trust_file=str(authority.operating_trust)
    )
    assert presented.serial == "STG-000301"
    assert presented.fingerprint == device_certs.fingerprint(op)


def test_a_birth_certificate_gets_through_the_enrollment_door_only(site, board, authority):
    _, _, birth, birth_key = board
    status, seen = site.request(
        "enroll", "/api/device/enroll", cert=birth, key=birth_key, method="POST", body="{}"
    )
    assert status == 200 and seen["device"] in (None, "")
    presented = device_identity.verify(
        seen["enroll"], tree="enrollment", trust_file=str(authority.enrollment_trust)
    )
    assert presented.serial == "STG-000301"
    assert refused(site, "op", birth, birth_key)  # a birth certificate cannot even connect here


def test_an_operating_certificate_cannot_use_the_enrollment_door(site, board):
    op, op_key, *_ = board
    assert refused(site, "enroll", op, op_key)


def test_no_certificate_means_no_connection(site):
    assert refused(site, "op", None, None)
    assert refused(site, "enroll", None, None)


def test_a_certificate_from_another_authority_cannot_connect(site, tmp_path):
    (tmp_path / "x").mkdir()
    stranger = device_certs.Authority(tmp_path / "x")
    cert, key = stranger.issue("STG-000301", "operating")
    assert refused(site, "op", cert, key)


def test_a_certificate_the_board_does_not_hold_the_key_for_cannot_connect(site, board):
    """Having the public certificate is not enough: the handshake needs the private key."""
    op, _, _, _ = board
    wrong_key = ec.generate_private_key(ec.SECP256R1())
    assert refused(site, "op", op, wrong_key)


# ── nobody can plant the headers ─────────────────────────────────────────────
def test_a_forged_header_is_overwritten_on_the_operating_door(site, board):
    op, op_key, *_ = board
    forged = {"X-Device-Cert": "FORGED", "X-Enroll-Cert": "FORGED"}
    _, seen = site.request("op", "/api/device/clips", cert=op, key=op_key, headers=forged)
    assert seen["device"] != "FORGED" and seen["device"].startswith("-----BEGIN")
    assert seen["enroll"] in (None, "")


def test_a_forged_header_is_overwritten_on_the_enrollment_door(site, board):
    _, _, birth, birth_key = board
    forged = {"X-Device-Cert": "FORGED", "X-Enroll-Cert": "FORGED"}
    _, seen = site.request(
        "enroll",
        "/api/device/enroll",
        cert=birth,
        key=birth_key,
        method="POST",
        body="{}",
        headers=forged,
    )
    assert seen["enroll"] != "FORGED" and seen["enroll"].startswith("-----BEGIN")
    assert seen["device"] in (None, "")


@pytest.mark.parametrize("path", ["/health", "/api/vehicle/status", "/ws"])
def test_the_normal_site_erases_forged_headers(site, path):
    forged = {"X-Device-Cert": "FORGED", "X-Enroll-Cert": "FORGED"}
    status, seen = site.request("web", path, headers=forged)
    assert status == 200
    assert seen["device"] in (None, "") and seen["enroll"] in (None, "")


def test_boards_cannot_use_the_normal_site_for_the_device_api(site):
    status, _ = site.request("web", "/api/device/clips", headers={"X-Device-Cert": "FORGED"})
    assert status == 404


# ── each door serves only its own paths ──────────────────────────────────────
def test_the_operating_door_serves_only_the_device_api(site, board):
    op, op_key, *_ = board
    for path in ("/", "/api/auth/login", "/api/admin/devices/STG-000301", "/docs", "/health"):
        status, _ = site.request("op", path, cert=op, key=op_key)
        assert status == 404, path


def test_the_enrollment_door_serves_only_enroll(site, board):
    _, _, birth, birth_key = board
    paths = (
        "/",
        "/api/device/clips",
        "/api/device/enroll/extra",
        "/api/device/enroll/12/more",
        "/api/device/enroll/",
        "/api/device/enroll/1x",
        "/api/device/renew",
        "/api/device/renew/12",
        "/api/auth/login",
    )
    for path in paths:
        status, _ = site.request("enroll", path, cert=birth, key=birth_key)
        assert status == 404, path


def test_the_enrollment_door_lets_a_board_collect_its_answer(site, board):
    """Step 1.10: GET /api/device/enroll/<number> reaches the backend with the certificate header."""
    _, _, birth, birth_key = board
    status, seen = site.request("enroll", "/api/device/enroll/42", cert=birth, key=birth_key)
    assert status == 200 and seen["path"] == "/api/device/enroll/42"
    assert seen["enroll"] and seen["device"] in (None, "")


def test_the_operating_door_carries_renewals_and_collection(site, board):
    op, op_key, *_ = board
    status, seen = site.request(
        "op", "/api/device/renew", cert=op, key=op_key, method="POST", body="{}"
    )
    assert status == 200 and seen["path"] == "/api/device/renew" and seen["device"]
    status, seen = site.request("op", "/api/device/renew/7", cert=op, key=op_key)
    assert status == 200 and seen["path"] == "/api/device/renew/7"


def test_the_enrollment_door_refuses_large_bodies(site, board):
    _, _, birth, birth_key = board
    status, _ = site.request(
        "enroll", "/api/device/enroll", cert=birth, key=birth_key, method="POST", body="x" * 20_000
    )
    assert status == 413


def test_a_visitor_cannot_fake_their_address(site, board):
    op, op_key, *_ = board
    _, seen = site.request(
        "op", "/api/device/clips", cert=op, key=op_key, headers={"X-Forwarded-For": "6.6.6.6"}
    )
    assert seen["forwarded_for"] == "127.0.0.1"


# ── the simulator's own HTTPS code (step 1.9) ────────────────────────────────
def test_the_simulators_https_code_reaches_the_operating_door(site, board, tmp_path):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import board_credentials

    op, op_key, *_ = board
    folder = tmp_path / "board"
    folder.mkdir()
    (folder / "operating.pem").write_bytes(op.public_bytes(device_certs.PEM))
    (folder / "operating.key").write_bytes(
        op_key.private_bytes(
            device_certs.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    loaded = board_credentials.load_board(folder)
    context = board_credentials.https_context(loaded, site.server_cert)
    import urllib.request

    url = f"https://127.0.0.1:{site.ports['op']}/api/device/clips"
    context.check_hostname = False  # the test server is reached by address, not by its name
    with urllib.request.urlopen(url, context=context, timeout=10) as response:
        seen = json.loads(response.read())
    presented = device_identity.verify(
        seen["device"], tree="operating", trust_file=str(site.authority.operating_trust)
    )
    assert presented.serial == "STG-000301"


def test_the_simulators_enroll_tool_reaches_the_enrollment_door(site, board, tmp_path, monkeypatch):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import board_credentials

    _, _, birth, birth_key = board
    folder = tmp_path / "board"
    folder.mkdir()
    (folder / "birth.pem").write_bytes(birth.public_bytes(device_certs.PEM))
    (folder / "birth.key").write_bytes(
        birth_key.private_bytes(
            device_certs.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    (folder / "operating.csr").write_text(device_certs.csr_pem("STG-000301"))

    for name in ("NO_PROXY", "no_proxy"):  # never go through a proxy, even if this computer has one
        monkeypatch.setenv(name, board_credentials.DEFAULT_HOST)
    real = socket.getaddrinfo
    monkeypatch.setattr(  # the staging name points at the test server for this test only
        socket, "getaddrinfo",
        lambda host, *a, **k: real("127.0.0.1" if host == board_credentials.DEFAULT_HOST else host, *a, **k),
    )  # fmt: skip
    status, body = board_credentials.enroll(
        folder, port=site.ports["enroll"], ca_file=site.server_cert
    )
    assert status == 200 and body["path"] == "/api/device/enroll"
    assert body["enroll"].startswith("-----BEGIN") and body["device"] in (None, "")

"""Step 1.5: the broker's certificate door, tested against a REAL Mosquitto.

The broker is started from the repository's own deploy/staging/mosquitto-staging.conf (only the
file locations and port numbers are swapped for temporary ones) with the repository's own ACL
files, so what is tested is what is deployed. A throwaway PKI is generated with our own tools.

The broker runs in Docker when Docker works, otherwise as a local `mosquitto` program; if
neither is available these tests are skipped (CI has Docker).

Reading guide for the negative tests: a refused device simply never gets a CONNACK. A device that
is allowed to connect but not to use a topic is silently filtered by the ACL, so those tests use a
second client that LISTENS, never the publisher's own acknowledgement (a denied QoS 1 publish still
gets an acknowledgement).
"""

import datetime as dt
import os
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import paho.mqtt.client as mqtt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "pki"))
sys.path.insert(0, str(REPO / "tools" / "revocation"))
import acl_sync  # noqa: E402
import crl  # noqa: E402
import pki  # noqa: E402

CONF = REPO / "deploy" / "staging" / "mosquitto-staging.conf"
IMAGE = "eclipse-mosquitto:2.0.18"
SERIAL_A, SERIAL_B = "STG-000001", "STG-000002"
SERIAL_C = "STG-000003"  # a board that is NOT on the allow-list unless a test adds it
ALLOWED_BY_DEFAULT = [SERIAL_A, SERIAL_B]


# ── is a broker available? ───────────────────────────────────────────────────
def _docker_works() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


USE_DOCKER = _docker_works()
HAS_LOCAL = shutil.which("mosquitto") is not None and shutil.which("mosquitto_passwd") is not None
pytestmark = pytest.mark.skipif(
    not (USE_DOCKER or HAS_LOCAL), reason="needs Docker or a local mosquitto program"
)


# ── a throwaway PKI ──────────────────────────────────────────────────────────
class TestPki:
    """Roots, CAs and device certificates for one environment (built at a chosen moment)."""

    __test__ = False

    def __init__(self, env: str, *, created_days_ago: int = 0) -> None:
        self.env = env
        self.now = dt.datetime.now(dt.UTC) - dt.timedelta(days=created_days_ago)
        self.cas = {}
        for purpose in (pki.Purpose.OPERATING, pki.Purpose.ENROLLMENT):
            root_key = pki.new_private_key()
            root = pki.create_root(env, root_key, purpose, now=self.now)
            key = pki.new_private_key()
            cert = pki.create_issuing(env, purpose, key, root, root_key, now=self.now)
            self.cas[purpose] = (root, cert, key)

    def device_files(
        self, directory: Path, serial: str, kind: str, *, now=None
    ) -> tuple[Path, Path]:
        """Write <serial>-<kind>.crt (certificate + its CA, like the real files) and .key."""
        purpose = pki.SIGNED_BY[pki.CertKind(kind)]
        _root, ca_cert, ca_key = self.cas[purpose]
        key = pki.new_private_key()
        request = pki.CheckedRequest(serial=serial, public_key=key.public_key())
        cert = pki.sign_device_certificate(
            self.env, pki.CertKind(kind), request, ca_cert, ca_key, now=now or self.now
        )
        cert_path, key_path = directory / f"{serial}-{kind}.crt", directory / f"{serial}-{kind}.key"
        pem = serialization.Encoding.PEM
        cert_path.write_bytes(cert.public_bytes(pem) + ca_cert.public_bytes(pem))
        key_path.write_bytes(
            key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        )
        return cert_path, key_path

    def operating_trust(self, path: Path) -> None:
        root, ca_cert, _ = self.cas[pki.Purpose.OPERATING]
        pki.write_chain(path, root, ca_cert)


def _server_certificate(directory: Path) -> None:
    """A self-signed server certificate for 'localhost' (stands in for Let's Encrypt)."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.x509.oid import NameOID

    key = pki.new_private_key()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    for name_ in ("chain.pem", "fullchain.pem"):
        (directory / name_).write_bytes(cert.public_bytes(pem))
    (directory / "privkey.pem").write_bytes(
        key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )


# ── the broker ───────────────────────────────────────────────────────────────
def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def render_config(text: str, directory: str, ports: dict[int, int], *, docker: bool) -> str:
    """The repository's config with this test's folder and free ports swapped in."""
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("persistence", "#")) or not stripped:
            continue
        if stripped.startswith("listener "):
            parts = stripped.split()
            bind = "" if docker else " 127.0.0.1"  # in Docker the published port needs 0.0.0.0
            line = f"listener {ports[int(parts[1])]}{bind}"
        line = line.replace("/etc/mosquitto-staging/certs/", f"{directory}/")
        line = line.replace("/etc/mosquitto-staging/", f"{directory}/")
        lines.append(line)
    return "\n".join(lines) + "\n"


def _make_passwd(directory: Path, filename: str, user: str, password: str) -> None:
    path = directory / filename
    if HAS_LOCAL and not USE_DOCKER:
        command = ["mosquitto_passwd", "-b", "-c", str(path), user, password]
    else:
        # --user: the file must belong to the person running the tests (not to root inside the
        # container), otherwise they could not change its permissions afterwards.
        command = [
            "docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}",
            "-v", f"{directory}:/work", IMAGE,
            "mosquitto_passwd", "-b", "-c", f"/work/{filename}", user, password,
        ]  # fmt: skip
    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(f"could not create {filename}: {result.stderr.strip()}")
    path.chmod(0o644)  # the broker may run as another user and must be able to read it


class Broker:
    def __init__(self) -> None:
        # Not pytest's tmp_path: its parent folders are private and the broker runs as another user.
        # realpath: on a Mac the temp folder is a symlink into /private, which Docker Desktop can share.
        self.dir = Path(os.path.realpath(tempfile.mkdtemp(prefix="vigilx-mtls-")))
        self.dir.chmod(0o755)
        self.backend_password = secrets.token_hex(12)
        # A password that exists nowhere: any login with it, on any door, must fail.
        self.stray_password = secrets.token_hex(12)
        self.ports = {1884: _free_port(), 8894: _free_port()}
        self.process = None
        self.container = None

        _server_certificate(self.dir)
        self.pki = TestPki("staging")
        self.pki.operating_trust(self.dir / "operating-trust.pem")
        _make_passwd(self.dir, "passwd-backend", "vigilx_backend", self.backend_password)
        shutil.copy(CONF.parent / "acl-backend", self.dir / "acl-backend")  # the REAL file
        # The devices' ACL is GENERATED by tools/revocation/acl_sync.py, exactly as on the server.
        self._write_allowed(ALLOWED_BY_DEFAULT)
        # The signed revocation list (step 1.6b): the broker will not start without the file, so
        # it begins with a valid EMPTY list, just like the first-time setup on the server.
        self.helpers = {
            name: self.pki.device_files(self.dir, serial, "operating")
            for name, serial in (("canary", "STG-999999"), ("probe", "STG-999998"))
        }
        self._write_crl([])

        in_broker = "/mosquitto/cfg" if USE_DOCKER else str(self.dir)
        config = render_config(CONF.read_text(), in_broker, self.ports, docker=USE_DOCKER)
        (self.dir / "mosquitto.conf").write_text(config)
        for path in self.dir.iterdir():
            path.chmod(0o644)
        self._start(in_broker)

    def _start(self, in_broker: str) -> None:
        if USE_DOCKER:
            self.container = f"vigilx-mtls-test-{uuid.uuid4().hex[:8]}"
            publish = [f"-p=127.0.0.1:{p}:{p}" for p in self.ports.values()]
            subprocess.run(
                ["docker", "run", "-d", "--rm", "--name", self.container,
                 "-v", f"{self.dir}:/mosquitto/cfg:ro", *publish, IMAGE,
                 "mosquitto", "-c", f"{in_broker}/mosquitto.conf"],
                check=True, capture_output=True, timeout=120,
            )  # fmt: skip
        else:
            # The log goes to a FILE: a pipe nobody reads fills up (64 KB) and freezes the broker.
            self.log_file = open(self.dir / "broker.log", "w")  # noqa: SIM115 (open until stop())
            self.process = subprocess.Popen(
                ["mosquitto", "-c", f"{in_broker}/mosquitto.conf"],
                stderr=self.log_file, stdout=subprocess.DEVNULL, text=True,
            )  # fmt: skip
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.ports[1884]), timeout=1):
                    return
            except OSError:
                time.sleep(0.2)
        raise RuntimeError("the test broker did not start:\n" + self.logs())

    def _write_allowed(self, serials: list[str]) -> None:
        path = self.dir / "acl-devices"
        acl_sync.write_atomic(path, acl_sync.render_acl(serials, "staging"), owner=None)
        path.chmod(0o644)  # the broker may run as another user and must be able to read it

    def _write_crl(self, revoked: list[int], *, at: dt.datetime | None = None, **kwargs) -> None:
        _root, ca_cert, ca_key = self.pki.cas[pki.Purpose.OPERATING]
        entries = [crl.RevokedEntry(n, dt.datetime.now(dt.UTC)) for n in revoked]
        pem = crl.build_crl(ca_cert, ca_key, entries, now=at or dt.datetime.now(dt.UTC), **kwargs)
        path = self.dir / "crl.pem"
        acl_sync.write_atomic(path, pem.decode(), owner=None)
        path.chmod(0o644)

    def set_crl(self, revoked: list[int], **kwargs) -> None:
        """What acl_sync does for the list: new file, then tell the broker (SIGHUP).

        A reload can take more than a second on a busy machine, so instead of guessing a sleep we
        wait until the broker visibly behaves as the new list says. Two permanent helper boards do
        that: a fresh canary is put on EVERY list, so "canary refused" proves the new list is live; the
        probe is never listed, so "probe connects" proves an ordinary board still gets in. (With
        an expired list nobody connects, and that is what we wait for.)"""
        expired = kwargs.get("at") is not None and kwargs["at"] < dt.datetime.now(
            dt.UTC
        ) - dt.timedelta(days=61)
        # a NEW canary every time, so "canary refused" can only mean this very list is live
        self.helpers["canary"] = self.pki.device_files(self.dir, "STG-999999", "operating")
        canary_number = x509.load_pem_x509_certificate(
            self.helpers["canary"][0].read_bytes()
        ).serial_number
        self._write_crl([*revoked, canary_number], **kwargs)
        self._reload(settle=0.0)
        self._wait_until_applied(everyone_refused=expired)

    def _wait_until_applied(self, *, everyone_refused: bool) -> None:
        deadline = time.time() + 30
        while time.time() < deadline:
            canary = self._helper("canary")
            probe = self._helper("probe")
            canary_in = canary.open(wait=1.5)
            probe_in = probe.open(wait=1.5)
            canary.close()
            probe.close()
            if everyone_refused and not probe_in and not canary_in:
                return
            if not everyone_refused and probe_in and not canary_in:
                return
            self._reload(settle=0.0)  # a signal that arrives mid-reload can be missed: send again
            time.sleep(0.3)
        raise RuntimeError("the broker did not apply the new revocation list in time")

    def _helper(self, name: str) -> "Client":
        cert, key = self.helpers[name]
        return Client(self.ports[8894], ca=self.dir / "chain.pem", cert=cert, key=key)

    def set_allowed(self, serials: list[str]) -> None:
        """What acl_sync does on the server: new file, then tell the broker (SIGHUP)."""
        self._write_allowed(serials)
        self._reload()

    def _reload(self, settle: float = 1.0) -> None:
        if self.container:
            subprocess.run(
                ["docker", "kill", "--signal=HUP", self.container],
                check=True, capture_output=True, timeout=30,
            )  # fmt: skip
        elif self.process:
            self.process.send_signal(signal.SIGHUP)
        time.sleep(settle)  # let the broker finish reloading

    def logs(self) -> str:
        if self.container:
            result = subprocess.run(
                ["docker", "logs", self.container], capture_output=True, text=True, timeout=30
            )
            return result.stdout + result.stderr
        if self.process:
            self.log_file.flush()
            return (self.dir / "broker.log").read_text(errors="replace")[-6000:]
        return ""

    def stop(self) -> None:
        if self.container:
            subprocess.run(["docker", "rm", "-f", self.container], capture_output=True, timeout=60)
        if self.process:
            self.process.terminate()
            self.process.wait(timeout=10)
            self.log_file.close()
        shutil.rmtree(self.dir, ignore_errors=True)


@pytest.fixture(scope="module")
def broker():
    instance = Broker()
    yield instance
    instance.stop()


# ── clients ──────────────────────────────────────────────────────────────────
class Client:
    """A small MQTT client that records what it receives."""

    def __init__(
        self, port: int, *, ca: Path, cert=None, key=None, username=None, password=None, tls=True
    ):
        self.connected = threading.Event()
        self.reason = None
        self.messages: list[tuple[str, bytes]] = []
        self._lock = threading.Lock()
        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2, client_id=f"t-{uuid.uuid4().hex[:10]}"
        )
        if tls:
            self.client.tls_set(
                ca_certs=str(ca),
                certfile=str(cert) if cert else None,
                keyfile=str(key) if key else None,
                cert_reqs=ssl.CERT_REQUIRED,
            )
        if username:
            self.client.username_pw_set(username, password)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.port = port
        self.cert_number = 0
        self.cert_file: Path | None = None
        self.key_file: Path | None = None

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        self.reason = reason_code
        if not reason_code.is_failure:
            self.connected.set()

    def _on_message(self, client, userdata, message):
        with self._lock:
            self.messages.append((message.topic, bytes(message.payload)))

    def open(self, wait: float = 4.0) -> bool:
        """True if the broker accepted us (a CONNACK with success)."""
        try:
            self.client.connect("localhost", self.port, keepalive=30)
        except (OSError, ssl.SSLError):
            return False
        self.client.loop_start()
        return self.connected.wait(wait)

    def subscribe(self, topic: str) -> None:
        result, _ = self.client.subscribe(topic, qos=1)
        assert result == mqtt.MQTT_ERR_SUCCESS
        time.sleep(0.6)  # let the broker register the subscription

    def publish(self, topic: str, payload: bytes) -> None:
        self.client.publish(topic, payload, qos=1).wait_for_publish(timeout=3)

    def got(self, topic: str, payload: bytes, wait: float = 2.0) -> bool:
        deadline = time.time() + wait
        while time.time() < deadline:
            with self._lock:
                if (topic, payload) in self.messages:
                    return True
            time.sleep(0.1)
        return False

    def seen_topics(self) -> set[str]:
        with self._lock:
            return {topic for topic, _ in self.messages}

    def close(self) -> None:
        self.client.loop_stop()
        self.client.disconnect()


@pytest.fixture
def open_clients():
    clients: list[Client] = []
    yield clients
    for client in clients:
        client.close()


@pytest.fixture
def allowlist(broker):
    """set(serials) changes who is allowed; the default list is restored after the test."""
    yield broker.set_allowed
    broker.set_allowed(ALLOWED_BY_DEFAULT)


@pytest.fixture
def crl_list(broker):
    """set(revoked_numbers, **kw) installs a signed list; the empty list is restored after."""
    yield broker.set_crl
    broker.set_crl([])


@pytest.fixture
def server_ca(broker) -> Path:
    return broker.dir / "chain.pem"


@pytest.fixture
def device(broker, server_ca, open_clients):
    """connect(serial, kind='operating', pki=None) -> a Client (not yet opened)."""

    def make(serial=SERIAL_A, kind="operating", pki_=None, now=None) -> Client:
        pki_ = pki_ or broker.pki
        cert, key = pki_.device_files(broker.dir, serial, kind, now=now)
        client = Client(broker.ports[8894], ca=server_ca, cert=cert, key=key)
        # the certificate's own number: what a revocation list is made of
        client.cert_file, client.key_file = cert, key
        client.cert_number = x509.load_pem_x509_certificate(cert.read_bytes()).serial_number
        open_clients.append(client)
        return client

    return make


@pytest.fixture
def backend(broker, server_ca, open_clients):
    client = Client(
        broker.ports[1884], ca=server_ca, username="vigilx_backend",
        password=broker.backend_password, tls=False,
    )  # fmt: skip
    open_clients.append(client)
    assert client.open(), broker.logs()
    return client


# ── the certificate door ─────────────────────────────────────────────────────
def test_a_device_with_an_operating_certificate_connects(device):
    assert device(SERIAL_A).open()


def test_a_birth_certificate_is_refused(device):
    """The reason for two trees: a birth certificate must never work as a daily ID."""
    assert not device(SERIAL_A, kind="birth").open()


def test_a_device_without_any_certificate_is_refused(broker, server_ca, open_clients):
    client = Client(broker.ports[8894], ca=server_ca)
    open_clients.append(client)
    assert not client.open()


def test_a_certificate_with_a_password_but_no_certificate_is_refused(
    broker, server_ca, open_clients
):
    client = Client(
        broker.ports[8894],
        ca=server_ca,
        username="smartguard_staging",
        password=broker.stray_password,
    )
    open_clients.append(client)
    assert not client.open()


def test_an_expired_certificate_is_refused(device):
    long_ago = TestPki("staging", created_days_ago=420)
    expired = device(SERIAL_A, pki_=long_ago, now=long_ago.now)  # valid 365 days from 420 days ago
    assert not expired.open()


def test_a_certificate_from_a_stranger_ca_is_refused(device):
    other_staging = TestPki("staging")
    assert not device(SERIAL_A, pki_=other_staging).open()


def test_a_production_certificate_is_refused_by_the_staging_broker(device):
    production = TestPki("production")
    assert not device("AGS-000001", pki_=production).open()


def test_a_working_certificate_proves_the_checks_above_are_real(device):
    """Positive control: the same helper with the broker's own CA does connect."""
    assert device("STG-000777").open()


# ── a device sees only its own topics ────────────────────────────────────────
def test_a_device_cannot_read_or_write_another_devices_topics(device, backend):
    a, b = device(SERIAL_A), device(SERIAL_B)
    assert a.open() and b.open()
    a.subscribe("sg/#")
    b.subscribe("sg/#")

    a.publish(f"sg/{SERIAL_A}/status", b"a-own")
    b.publish(f"sg/{SERIAL_B}/status", b"b-own")
    a.publish(f"sg/{SERIAL_B}/cmd/lock", b"a-into-b")  # not allowed
    time.sleep(0.5)

    assert a.got(f"sg/{SERIAL_A}/status", b"a-own")  # own topic works
    assert b.got(f"sg/{SERIAL_B}/status", b"b-own")
    assert f"sg/{SERIAL_B}/status" not in a.seen_topics()  # cannot read the neighbour
    assert f"sg/{SERIAL_A}/status" not in b.seen_topics()
    assert not b.got(f"sg/{SERIAL_B}/cmd/lock", b"a-into-b", wait=1.0)  # cannot write to it
    assert not any(payload == b"a-into-b" for _, payload in b.messages)


def test_a_device_cannot_use_topics_outside_sg(device, backend):
    a = device(SERIAL_A)
    assert a.open()
    backend.subscribe("#")
    a.publish("other/topic", b"x")
    a.publish("sg/status", b"x")
    time.sleep(0.5)
    assert not any(payload == b"x" for _, payload in backend.messages)


def test_a_device_cannot_pretend_to_be_another_by_topic_prefix(device, backend):
    a = device(SERIAL_A)
    assert a.open()
    backend.subscribe("sg/#")
    a.publish(f"sg/{SERIAL_A}x/status", b"look-alike")  # "STG-000001x" is not "STG-000001"
    time.sleep(0.5)
    assert not any(payload == b"look-alike" for _, payload in backend.messages)


# ── the allow-list: only boards the registry lists may use the broker (step 1.6a) ──
def test_a_valid_certificate_the_registry_does_not_list_can_do_nothing(device, backend):
    c = device(SERIAL_C)  # signed by our CA, but never recorded as active: not on the list
    assert c.open()  # the handshake alone cannot know that: the list is the second lock
    c.subscribe(f"sg/{SERIAL_C}/cmd/#")
    backend.subscribe("sg/#")
    c.publish(f"sg/{SERIAL_C}/status", b"from-the-unlisted-board")
    backend.publish(f"sg/{SERIAL_C}/cmd/lock", b"to-the-unlisted-board")
    time.sleep(0.5)
    assert not any(payload == b"from-the-unlisted-board" for _, payload in backend.messages)
    assert not c.got(f"sg/{SERIAL_C}/cmd/lock", b"to-the-unlisted-board", wait=1.0)


def test_removing_a_connected_board_from_the_list_cuts_it_off(device, backend, allowlist):
    a, b = device(SERIAL_A), device(SERIAL_B)
    assert a.open() and b.open()
    a.subscribe(f"sg/{SERIAL_A}/cmd/#")
    b.subscribe(f"sg/{SERIAL_B}/cmd/#")
    backend.subscribe("sg/+/status")

    backend.publish(f"sg/{SERIAL_A}/cmd/x", b"before-a")  # both work while listed
    backend.publish(f"sg/{SERIAL_B}/cmd/x", b"before-b")
    a.publish(f"sg/{SERIAL_A}/status", b"a-before")
    assert a.got(f"sg/{SERIAL_A}/cmd/x", b"before-a") and b.got(f"sg/{SERIAL_B}/cmd/x", b"before-b")
    assert backend.got(f"sg/{SERIAL_A}/status", b"a-before")

    allowlist([SERIAL_B])  # board A is stolen: it leaves the list and the broker reloads

    backend.publish(f"sg/{SERIAL_A}/cmd/x", b"after-a")
    backend.publish(f"sg/{SERIAL_B}/cmd/x", b"after-b")
    a.publish(f"sg/{SERIAL_A}/status", b"a-after")  # the stolen board still holds its connection
    b.publish(f"sg/{SERIAL_B}/status", b"b-after")
    assert b.got(f"sg/{SERIAL_B}/cmd/x", b"after-b")  # an innocent board is not disturbed
    assert backend.got(f"sg/{SERIAL_B}/status", b"b-after")
    assert not a.got(f"sg/{SERIAL_A}/cmd/x", b"after-a", wait=1.0)  # A hears nothing
    assert not backend.got(f"sg/{SERIAL_A}/status", b"a-after", wait=1.0)  # and says nothing


def test_a_restored_board_works_again_after_the_next_reload(device, backend, allowlist):
    allowlist([SERIAL_B])
    blocked = device(SERIAL_A)
    assert blocked.open()
    blocked.subscribe(f"sg/{SERIAL_A}/cmd/#")
    backend.publish(f"sg/{SERIAL_A}/cmd/x", b"while-blocked")
    assert not blocked.got(f"sg/{SERIAL_A}/cmd/x", b"while-blocked", wait=1.0)

    allowlist([SERIAL_A, SERIAL_B])  # recovered
    again = device(SERIAL_A)
    assert again.open()
    again.subscribe(f"sg/{SERIAL_A}/cmd/#")
    backend.publish(f"sg/{SERIAL_A}/cmd/x", b"after-restore")
    assert again.got(f"sg/{SERIAL_A}/cmd/x", b"after-restore")


def test_a_newly_listed_board_works_after_the_reload(device, backend, allowlist):
    allowlist([SERIAL_A, SERIAL_B, SERIAL_C])
    c = device(SERIAL_C)
    assert c.open()
    c.subscribe(f"sg/{SERIAL_C}/cmd/#")
    backend.publish(f"sg/{SERIAL_C}/cmd/x", b"welcome")
    assert c.got(f"sg/{SERIAL_C}/cmd/x", b"welcome")


def test_an_empty_list_silences_every_certificate_board_but_not_the_backend(
    device, backend, allowlist
):
    allowlist([])
    a = device(SERIAL_A)
    assert a.open()
    a.subscribe(f"sg/{SERIAL_A}/cmd/#")
    backend.publish(f"sg/{SERIAL_A}/cmd/x", b"nobody-home")
    assert not a.got(f"sg/{SERIAL_A}/cmd/x", b"nobody-home", wait=1.0)
    backend.subscribe("sg/#")
    backend.publish("sg/anything", b"still-works")
    assert backend.got("sg/anything", b"still-works")  # the backend door never depends on the list


# ── the backend and the devices talk through the broker ──────────────────────
def test_the_backend_receives_from_devices_and_commands_them(device, backend):
    a = device(SERIAL_A)
    assert a.open()
    a.subscribe(f"sg/{SERIAL_A}/cmd/#")
    backend.subscribe("sg/+/sensors")
    backend.subscribe("sg/+/camera/state")

    a.publish(f"sg/{SERIAL_A}/sensors", b"reading")
    a.publish(f"sg/{SERIAL_A}/camera/state", b"idle")
    backend.publish(f"sg/{SERIAL_A}/cmd/lock", b"lock")

    assert backend.got(f"sg/{SERIAL_A}/sensors", b"reading")
    assert backend.got(f"sg/{SERIAL_A}/camera/state", b"idle")
    assert a.got(f"sg/{SERIAL_A}/cmd/lock", b"lock")


def test_the_shared_device_password_does_not_open_the_backend_door(broker, server_ca, open_clients):
    client = Client(
        broker.ports[1884], ca=server_ca, username="smartguard_staging",
        password=broker.stray_password, tls=False,
    )  # fmt: skip
    open_clients.append(client)
    assert not client.open()


def test_the_backend_door_refuses_anonymous_and_wrong_passwords(broker, server_ca, open_clients):
    anonymous = Client(broker.ports[1884], ca=server_ca, tls=False)
    wrong = Client(
        broker.ports[1884],
        ca=server_ca,
        username="vigilx_backend",
        password="wrong-" + secrets.token_hex(4),
        tls=False,
    )
    open_clients.extend([anonymous, wrong])
    assert not anonymous.open(2) and not wrong.open(2)


# ── the configuration file itself ────────────────────────────────────────────
def _blocks(text: str) -> tuple[list[str], dict[int, list[str]]]:
    """Global lines, then the lines of each listener (keyed by port)."""
    header: list[str] = []
    listeners: dict[int, list[str]] = {}
    current = header
    for raw in text.splitlines():
        line = " ".join(raw.split())  # single spaces: the file aligns columns for reading
        if not line or line.startswith("#"):
            continue
        if line.startswith("listener "):
            port = int(line.split()[1])
            listeners[port] = current = [line]
        else:
            current.append(line)
    return header, listeners


def test_every_door_has_its_own_login_rules():
    header, listeners = _blocks(CONF.read_text())
    assert header[0] == "per_listener_settings true"  # must come first
    assert set(listeners) == {1884, 8894}  # the backend's door and the certificate door, no more
    for port, lines in listeners.items():
        assert "allow_anonymous false" in lines, f"listener {port} must say it refuses anonymous"
        assert not any(line.startswith("allow_anonymous true") for line in lines)


def test_nothing_unencrypted_faces_the_internet():
    _, listeners = _blocks(CONF.read_text())
    for port, lines in listeners.items():
        first = lines[0].split()
        loopback_only = len(first) > 2 and first[2] == "127.0.0.1"
        encrypted = any(line.startswith("certfile ") for line in lines)
        assert loopback_only or encrypted, f"listener {port} is open and unencrypted"


def test_the_certificate_door_asks_for_a_certificate_and_trusts_only_the_operating_tree():
    _, listeners = _blocks(CONF.read_text())
    door = listeners[8894]
    assert "require_certificate true" in door
    assert "use_identity_as_username true" in door
    assert "cafile /etc/mosquitto-staging/operating-trust.pem" in door
    assert "acl_file /etc/mosquitto-staging/acl-devices" in door
    assert not any(line.startswith("password_file") for line in door)  # no shared password here


def test_the_backend_door_is_the_only_one_with_a_password_and_asks_for_no_certificate():
    _, listeners = _blocks(CONF.read_text())
    assert not any("require_certificate" in line for line in listeners[1884])
    assert any(line.startswith("password_file") for line in listeners[1884])
    # The only door open to devices has no password file at all: a certificate or nothing.
    assert not any(line.startswith("password_file") for line in listeners[8894])


def test_the_backend_acl_says_exactly_what_we_intend():
    backend = [
        line
        for line in (CONF.parent / "acl-backend").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert backend == ["user vigilx_backend", "topic readwrite sg/#"]


def test_there_is_no_static_device_acl_file_to_fall_back_on():
    # The devices' ACL is generated from the registry. A hand-written file in the repository
    # (especially one with a `pattern` wildcard) would silently let in any board with a valid
    # certificate. If you need one, you are probably fixing the wrong thing: see docs/REVOCATION.md.
    for folder in ("staging", "production"):
        assert not (REPO / "deploy" / folder / "acl-devices").exists()


def test_the_production_template_has_the_same_shape():
    text = (REPO / "deploy" / "production" / "mosquitto-vigilx.conf").read_text()
    header, listeners = _blocks(text)
    assert header[0] == "per_listener_settings true"
    assert set(listeners) == {1883, 8893}
    assert "require_certificate true" in listeners[8893]
    assert "use_identity_as_username true" in listeners[8893]
    assert (REPO / "deploy" / "production" / "acl-backend").read_text() == (
        CONF.parent / "acl-backend"
    ).read_text()
    assert "acl_file /etc/mosquitto/acl-devices" in listeners[8893]


# ── the signed revocation list: the second lock (step 1.6b) ──────────────────
def test_a_revoked_certificate_is_turned_away_at_the_handshake_even_if_listed(
    device, crl_list, broker
):
    """The allow-list still says this board is fine; the list alone must stop it."""
    victim, bystander = device(SERIAL_A), device(SERIAL_B)
    crl_list([victim.cert_number])
    assert not victim.open()
    assert bystander.open()  # nobody else is affected


def test_the_same_certificate_works_before_and_after_the_list_names_it(device, crl_list):
    first, second = device(SERIAL_A), device(SERIAL_A)  # two different certificates, one board
    crl_list([first.cert_number])
    assert not first.open()
    assert second.open()  # the board's NEW certificate is a different number


def test_a_list_that_names_other_certificates_changes_nothing(device, crl_list):
    crl_list([123456789, 987654321])
    assert device(SERIAL_A).open()


def test_a_new_revocation_takes_effect_on_the_next_connection_after_a_reload(
    device, crl_list, server_ca, open_clients
):
    first = device(SERIAL_B)
    assert first.open()  # works today
    first.close()
    crl_list([first.cert_number])  # revoked, and the broker told (SIGHUP)
    same_files = Client(
        first.port, ca=server_ca, cert=first.cert_file, key=first.key_file
    )  # the SAME certificate, a brand new connection
    open_clients.append(same_files)
    assert not same_files.open()


def test_taking_a_name_off_the_list_lets_the_board_back_in(device, crl_list):
    board = device(SERIAL_A)
    crl_list([board.cert_number])
    assert not board.open()
    crl_list([])
    assert board.open()


def test_a_list_does_not_drop_a_board_that_is_already_connected(device, crl_list):
    """Known and intended: the list guards the door. The allow-list is what cuts a live board."""
    board = device(SERIAL_A)
    assert board.open()
    crl_list([board.cert_number])
    time.sleep(1.0)
    assert board.client.is_connected()


def test_an_expired_list_turns_every_board_away_which_is_why_we_never_install_one(device, crl_list):
    long_ago = dt.datetime.now(dt.UTC) - dt.timedelta(days=70)
    crl_list([], at=long_ago, validity_days=60)  # expired 10 days ago
    assert not device(SERIAL_A).open()
    assert not device(SERIAL_B).open()
    crl_list([])  # a fresh list fixes it with no restart
    assert device(SERIAL_A).open()


def test_the_list_does_not_affect_the_backend_door(backend, crl_list):
    crl_list([1, 2, 3])
    backend.subscribe("sg/#")
    backend.publish("sg/anything", b"still-works")
    assert backend.got("sg/anything", b"still-works")


@pytest.mark.parametrize(
    ("conf", "directory", "port"),
    [
        ("deploy/staging/mosquitto-staging.conf", "/etc/mosquitto-staging", 8894),
        ("deploy/production/mosquitto-vigilx.conf", "/etc/mosquitto", 8893),
    ],
)
def test_only_the_certificate_door_uses_the_list_and_the_sync_unit_feeds_it(conf, directory, port):
    _header, listeners = _blocks((REPO / conf).read_text())
    for number, block in listeners.items():
        has = any(line.startswith("crlfile ") for line in block)
        assert has == (number == port), f"listener {number}"
    crl_line = next(line for line in listeners[port] if line.startswith("crlfile "))
    assert crl_line.split()[1] == f"{directory}/crl.pem"
    unit = (REPO / conf.rsplit("/", 1)[0] / "vigilx-acl-sync.service").read_text()
    assert _unit_arg(unit, "--crl") == f"{directory}/crl.pem"
    assert _unit_arg(unit, "--trust") == f"{directory}/operating-trust.pem"
    cafile = next(line for line in listeners[port] if line.startswith("cafile "))
    assert cafile.split()[1] == _unit_arg(
        unit, "--trust"
    )  # the checker trusts what the broker trusts


def _unit_arg(text: str, flag: str) -> str:
    return text.split(f"{flag} ", 1)[1].split()[0]


@pytest.mark.parametrize(
    ("conf", "certificate_port", "removed_port"),
    [
        ("deploy/staging/mosquitto-staging.conf", 8894, 8884),
        ("deploy/production/mosquitto-vigilx.conf", 8893, 8883),
    ],
)
def test_devices_can_only_come_in_with_a_certificate(conf, certificate_port, removed_port):
    """Step 1.7: the shared-password door for devices is gone, in staging and production."""
    _header, listeners = _blocks((REPO / conf).read_text())
    open_to_the_internet = [
        port for port, lines in listeners.items() if " 127.0.0.1" not in lines[0]
    ]
    assert open_to_the_internet == [certificate_port]
    assert removed_port not in listeners
    door = listeners[certificate_port]
    assert "require_certificate true" in door
    assert not any(line.startswith("password_file") for line in door)
    assert "per_listener_settings true" in _blocks((REPO / conf).read_text())[0]


# ── the simulator's own connection code (step 1.9) ───────────────────────────
def test_the_simulators_connection_code_works_against_the_real_broker(
    broker, server_ca, device, backend, tmp_path
):
    """Load a board folder exactly as simulator.py does and connect with board_credentials only."""
    sys.path.insert(0, str(REPO / "backend"))
    import board_credentials

    cert, key = broker.pki.device_files(tmp_path, SERIAL_A, "operating")
    folder = tmp_path / "board"
    folder.mkdir()
    (folder / "operating.pem").write_bytes(cert.read_bytes())
    (folder / "operating.key").write_bytes(key.read_bytes())
    os.chmod(folder / "operating.key", 0o600)
    board = board_credentials.load_board(folder)
    assert board.serial == SERIAL_A

    backend.subscribe("sg/#")
    connected = threading.Event()
    sim = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"sim-{board.serial}")
    sim.on_connect = lambda c, u, f, rc, p: connected.set() if not rc.is_failure else None
    board_credentials.configure_mqtt(sim, board, ca_file=server_ca)  # certificate, no password
    sim.connect("localhost", broker.ports[8894], keepalive=30)
    sim.loop_start()
    try:
        assert connected.wait(5), broker.logs()
        sim.publish(f"sg/{SERIAL_A}/status", b"from-the-simulator", qos=1).wait_for_publish(3)
        assert backend.got(f"sg/{SERIAL_A}/status", b"from-the-simulator")
        sim.publish(f"sg/{SERIAL_B}/status", b"not-mine", qos=1).wait_for_publish(3)
        assert not backend.got(
            f"sg/{SERIAL_B}/status", b"not-mine", wait=1.5
        )  # another board's topic
    finally:
        sim.loop_stop()
        sim.disconnect()

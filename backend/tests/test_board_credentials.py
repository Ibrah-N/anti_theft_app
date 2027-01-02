"""Step 1.9: the board folder the simulator uses to prove who it is.

Everything here is about refusing a wrong or unsafe folder with a clear message, and about the
simulator only ever talking to staging.
"""

import datetime as dt
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from tests import device_certs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import board_credentials as bc  # noqa: E402

PEM = serialization.Encoding.PEM
NO_PASSWORD = serialization.NoEncryption()


def key_pem(key, password: bytes | None = None) -> bytes:
    encryption = serialization.BestAvailableEncryption(password) if password else NO_PASSWORD
    return key.private_bytes(PEM, serialization.PrivateFormat.PKCS8, encryption)


@pytest.fixture
def authority(tmp_path):
    (tmp_path / "trust").mkdir()
    return device_certs.Authority(tmp_path / "trust")


def write_board(
    folder: Path, authority, *, serial="STG-000401", kind="operating", cert=None, key=None
):
    """Lay files out the way docs/SIMULATOR.md says (certificate then its CA, and the key)."""
    folder.mkdir(exist_ok=True)
    if cert is None:
        cert, key = authority.issue(serial, kind)
    tree = authority.operating if kind == "operating" else authority.enrollment
    (folder / f"{kind}.pem").write_bytes(cert.public_bytes(PEM) + tree.ca.public_bytes(PEM))
    (folder / f"{kind}.key").write_bytes(key_pem(key))
    os.chmod(folder / f"{kind}.key", 0o600)
    return folder


# ── a good folder ────────────────────────────────────────────────────────────
def test_a_good_folder_gives_the_boards_identity(tmp_path, authority):
    board = bc.load_board(write_board(tmp_path / "b", authority))
    assert board.serial == "STG-000401"
    assert board.warnings == ()
    assert board.cert_file.name == "operating.pem"


def test_the_birth_certificate_loads_as_birth_only(tmp_path, authority):
    folder = write_board(tmp_path / "b", authority, kind="birth")
    assert bc.load_board(folder, kind="birth").serial == "STG-000401"
    with pytest.raises(
        bc.BoardError, match="operating"
    ):  # there is no operating.pem in this folder
        bc.load_board(folder)


# ── wrong folders are refused, with a clear message ──────────────────────────
def test_a_missing_folder_or_files_are_refused(tmp_path, authority):
    with pytest.raises(bc.BoardError, match="does not exist"):
        bc.load_board(tmp_path / "nope")
    (tmp_path / "empty").mkdir()
    with pytest.raises(bc.BoardError, match="cannot read"):
        bc.load_board(tmp_path / "empty")


def test_a_key_that_does_not_belong_to_the_certificate_is_refused(tmp_path, authority):
    folder = write_board(tmp_path / "b", authority)
    (folder / "operating.key").write_bytes(key_pem(ec.generate_private_key(ec.SECP256R1())))
    with pytest.raises(bc.BoardError, match="does not belong"):
        bc.load_board(folder)


def test_a_key_with_a_passphrase_or_garbage_is_refused(tmp_path, authority):
    cert, key = authority.issue("STG-000401")
    folder = write_board(tmp_path / "b", authority, cert=cert, key=key)
    (folder / "operating.key").write_bytes(key_pem(key, b"correct horse battery"))
    with pytest.raises(bc.BoardError, match="passphrase"):
        bc.load_board(folder)
    (folder / "operating.key").write_bytes(b"not a key")
    with pytest.raises(bc.BoardError, match="private key"):
        bc.load_board(folder)
    (folder / "operating.pem").write_bytes(b"not a certificate")
    with pytest.raises(bc.BoardError, match="PEM certificate"):
        bc.load_board(folder)


def test_the_wrong_kind_of_certificate_is_refused(tmp_path, authority):
    # a birth certificate saved under the operating name
    birth, key = authority.issue("STG-000401", "birth")
    folder = tmp_path / "b"
    folder.mkdir()
    (folder / "operating.pem").write_bytes(birth.public_bytes(PEM))
    (folder / "operating.key").write_bytes(key_pem(key))
    with pytest.raises(bc.BoardError, match="not issued by"):
        bc.load_board(folder)


def test_a_certificate_that_is_not_a_client_certificate_is_refused(tmp_path, authority):
    key = ec.generate_private_key(ec.SECP256R1())
    cert = device_certs.hand_made(authority.operating, "STG-000401", server_auth_only=True, key=key)
    folder = write_board(tmp_path / "b", authority, cert=cert, key=key)
    with pytest.raises(bc.BoardError, match="client"):
        bc.load_board(folder)


def test_a_name_that_is_not_a_serial_is_refused(tmp_path, authority):
    key = ec.generate_private_key(ec.SECP256R1())
    cert = device_certs.hand_made(authority.operating, "esp-001", key=key)  # the old made-up name
    folder = write_board(tmp_path / "b", authority, cert=cert, key=key)
    with pytest.raises(bc.BoardError, match="not a device serial"):
        bc.load_board(folder)


def test_expired_and_not_yet_valid_certificates_are_refused(tmp_path, authority):
    folder = write_board(tmp_path / "b", authority)
    now = dt.datetime.now(dt.UTC)
    with pytest.raises(bc.BoardError, match="expired"):
        bc.load_board(folder, now=now + dt.timedelta(days=400))
    with pytest.raises(bc.BoardError, match="not valid yet"):
        bc.load_board(folder, now=now - dt.timedelta(days=2))


# ── warnings, not refusals ───────────────────────────────────────────────────
def test_a_certificate_about_to_expire_and_a_readable_key_give_warnings(tmp_path, authority):
    folder = write_board(tmp_path / "b", authority)
    os.chmod(folder / "operating.key", 0o644)
    soon = dt.datetime.now(dt.UTC) + dt.timedelta(days=340)
    board = bc.load_board(folder, now=soon)
    text = " ".join(board.warnings)
    assert "expires on" in text and "chmod 600" in text


# ── staging only ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "host",
    ["vigilx-staging.duckdns.org", "VigilX-Staging.duckdns.org", "localhost", "127.0.0.1", "[::1]"],
)
def test_staging_and_this_computer_are_allowed(host):
    assert bc.check_target(host) == host


@pytest.mark.parametrize(
    "host",
    [
        "vigilx.duckdns.org",  # production
        "vigilx-staging.duckdns.org.evil.com",
        "evil-staging.duckdns.org",  # someone else's name that merely contains "staging"
        "staging.duckdns.org",
        "example.com",
        "192.168.1.5",
        "16.178.147.129",  # the server's own address: still not the staging name
        "",
    ],
)
def test_production_and_look_alikes_are_refused(host):
    with pytest.raises(bc.BoardError, match="not our staging server"):
        bc.check_target(host)


# ── how the certificate is handed to the connection code ─────────────────────
def test_mqtt_is_set_up_with_the_certificate_and_no_password(tmp_path, authority):
    board = bc.load_board(write_board(tmp_path / "b", authority))
    client = MagicMock()
    bc.configure_mqtt(client, board, ca_file=tmp_path / "ca.pem")
    kwargs = client.tls_set.call_args.kwargs
    assert kwargs["certfile"] == str(board.cert_file) and kwargs["keyfile"] == str(board.key_file)
    assert kwargs["cert_reqs"].name == "CERT_REQUIRED"
    client.username_pw_set.assert_not_called()


def test_the_check_tool_reports_plainly(tmp_path, authority, capsys):
    folder = write_board(tmp_path / "b", authority)
    assert bc._main(["check", "--board", str(folder)]) == 0
    assert "OK: board STG-000401" in capsys.readouterr().out
    assert bc._main(["check", "--board", str(tmp_path / "missing")]) == 1
    assert "ERROR" in capsys.readouterr().out
    assert (
        bc._main(["enroll", "--board", str(folder), "--host", "vigilx.duckdns.org"]) == 1
    )  # no birth files


# ── step 1.10: renew and collect ─────────────────────────────────────────────
class FakeServer:
    """Stands in for the network: records what the board sent, answers what we script."""

    def __init__(self):
        self.calls = []
        self.answers = []

    def __call__(self, request, context):
        body = request.data.decode() if request.data else None
        self.calls.append((request.get_method(), request.full_url, body))
        return self.answers.pop(0)


@pytest.fixture
def fake(monkeypatch):
    server = FakeServer()
    monkeypatch.setattr(bc, "_call", server)
    return server


def signed_for(authority, csr_pem: str, *, serial="STG-000401", days=365):
    """What the factory hands back for a board's request."""
    from cryptography.hazmat.primitives import hashes

    csr = x509.load_pem_x509_csr(csr_pem.encode())
    now = dt.datetime.now(dt.UTC)
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, serial)]))
        .issuer_name(authority.operating.ca.subject)
        .public_key(csr.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False
        )
        .sign(authority.operating.key, hashes.SHA256())
    )


def expiring_board(tmp_path, authority, days):
    key = ec.generate_private_key(ec.SECP256R1())
    cert = device_certs.hand_made(authority.operating, "STG-000401", days=days, key=key)
    folder = write_board(tmp_path / "board", authority, cert=cert, key=key)
    birth, birth_key = authority.issue("STG-000401", "birth")
    write_board(folder, authority, kind="birth", cert=birth, key=birth_key)
    return folder


def test_renew_makes_a_new_key_and_asks_through_the_operating_door(tmp_path, authority, fake):
    folder = expiring_board(tmp_path, authority, 20)
    fake.answers.append((200, {"request_id": 7, "status": "pending"}))
    status, _ = bc.renew(folder)
    assert status == 200
    method, url, body = fake.calls[0]
    assert url == f"https://{bc.DEFAULT_HOST}:8444/api/device/renew" and method == "POST"
    csr = x509.load_pem_x509_csr(json.loads(body)["csr_pem"].encode())
    old = serialization.load_pem_private_key((folder / "operating.key").read_bytes(), None)
    assert csr.public_key() != old.public_key()  # a NEW key
    assert (folder / "next" / "next.key").stat().st_mode & 0o777 == 0o600
    assert json.loads((folder / "next" / "request.json").read_text()) == {
        "request_id": 7,
        "kind": "renewal",
    }


def test_renew_twice_keeps_the_same_new_key(tmp_path, authority, fake):
    folder = expiring_board(tmp_path, authority, 20)
    fake.answers += [(200, {"request_id": 7}), (200, {"request_id": 7})]
    bc.renew(folder)
    first = (folder / "next" / "next.key").read_bytes()
    bc.renew(folder)
    assert (folder / "next" / "next.key").read_bytes() == first
    assert json.loads(fake.calls[0][2]) == json.loads(fake.calls[1][2])


def test_an_expired_certificate_falls_back_to_the_birth_certificate(tmp_path, authority, fake):
    key = ec.generate_private_key(ec.SECP256R1())
    cert = device_certs.hand_made(
        authority.operating, "STG-000401", days=10, start_days=-50, key=key
    )
    folder = write_board(tmp_path / "board", authority, cert=cert, key=key)
    birth, birth_key = authority.issue("STG-000401", "birth")
    write_board(folder, authority, kind="birth", cert=birth, key=birth_key)
    fake.answers.append((200, {"request_id": 9}))
    bc.renew(folder)
    assert fake.calls[0][1] == f"https://{bc.DEFAULT_HOST}:8445/api/device/enroll"
    assert json.loads((folder / "next" / "request.json").read_text())["kind"] == "enrollment"


def test_expired_and_no_birth_certificate_says_so(tmp_path, authority, fake):
    key = ec.generate_private_key(ec.SECP256R1())
    cert = device_certs.hand_made(
        authority.operating, "STG-000401", days=10, start_days=-50, key=key
    )
    folder = write_board(tmp_path / "board", authority, cert=cert, key=key)
    with pytest.raises(bc.BoardError, match="no birth.pem"):
        bc.renew(folder)
    assert fake.calls == []


def test_switching_from_renewal_to_enrollment_starts_with_a_fresh_key(tmp_path, authority, fake):
    folder = expiring_board(tmp_path, authority, 20)
    fake.answers.append((200, {"request_id": 7}))
    bc.renew(folder)
    first = (folder / "next" / "next.key").read_bytes()
    later = dt.datetime.now(dt.UTC) + dt.timedelta(days=30)  # the operating certificate has expired
    fake.answers.append((200, {"request_id": 8}))
    bc.renew(folder, now=later)
    assert (folder / "next" / "next.key").read_bytes() != first
    assert json.loads((folder / "next" / "request.json").read_text())["kind"] == "enrollment"


def test_renew_refuses_other_servers(tmp_path, authority, fake):
    folder = expiring_board(tmp_path, authority, 20)
    with pytest.raises(bc.BoardError):
        bc.renew(folder, "vigilx.duckdns.org")
    assert fake.calls == []


def asked(folder, authority, fake, request_id=7):
    fake.answers.append((200, {"request_id": request_id}))
    bc.renew(folder)
    csr = (folder / "next" / "next.csr").read_text()
    return csr, signed_for(authority, csr)


def test_collect_while_waiting_changes_nothing(tmp_path, authority, fake):
    folder = expiring_board(tmp_path, authority, 20)
    asked(folder, authority, fake)
    before = (folder / "operating.pem").read_bytes()
    fake.answers.append((200, {"status": "pending", "certificate_pem": None}))
    state, _ = bc.collect(folder)
    assert state == "pending" and (folder / "operating.pem").read_bytes() == before
    assert fake.calls[-1][1] == f"https://{bc.DEFAULT_HOST}:8444/api/device/renew/7"


def test_collect_installs_the_new_certificate_and_keeps_the_old_one(tmp_path, authority, fake):
    folder = expiring_board(tmp_path, authority, 20)
    csr, new = asked(folder, authority, fake)
    old_pem = (folder / "operating.pem").read_bytes()
    new_key = (folder / "next" / "next.key").read_bytes()
    fake.answers.append(
        (200, {"status": "issued", "certificate_pem": new.public_bytes(PEM).decode()})
    )
    state, message = bc.collect(folder)
    assert state == "installed" and "valid until" in message
    assert (folder / "operating.key").read_bytes() == new_key
    assert (folder / "operating.key").stat().st_mode & 0o777 == 0o600
    assert bc.load_board(folder).not_after == new.not_valid_after_utc
    assert not (folder / "next").exists()
    saved = sorted((folder / "previous").iterdir())
    assert len(saved) == 2 and any(p.read_bytes() == old_pem for p in saved)


def test_collect_refuses_a_certificate_for_another_key(tmp_path, authority, fake):
    folder = expiring_board(tmp_path, authority, 20)
    asked(folder, authority, fake)
    other = signed_for(authority, device_certs.csr_pem("STG-000401"))
    before = (folder / "operating.pem").read_bytes(), (folder / "operating.key").read_bytes()
    fake.answers.append(
        (200, {"status": "issued", "certificate_pem": other.public_bytes(PEM).decode()})
    )
    with pytest.raises(bc.BoardError, match="not for our new key"):
        bc.collect(folder)
    assert (
        (folder / "operating.pem").read_bytes(),
        (folder / "operating.key").read_bytes(),
    ) == before
    assert (folder / "next").exists()


def test_collect_refuses_another_board_or_another_authority(tmp_path, authority, fake):
    folder = expiring_board(tmp_path, authority, 20)
    csr, _ = asked(folder, authority, fake)
    wrong_name = signed_for(authority, csr, serial="STG-000999")
    fake.answers.append(
        (200, {"status": "issued", "certificate_pem": wrong_name.public_bytes(PEM).decode()})
    )
    with pytest.raises(bc.BoardError, match="different board"):
        bc.collect(folder)
    # a certificate from the ENROLLMENT tree must not be installed as an operating certificate
    csr_obj = x509.load_pem_x509_csr(csr.encode())
    from cryptography.hazmat.primitives import hashes

    now = dt.datetime.now(dt.UTC)
    wrong_ca = (
        x509.CertificateBuilder()
        .subject_name(csr_obj.subject)
        .issuer_name(authority.enrollment.ca.subject)
        .public_key(csr_obj.public_key())
        .serial_number(5)
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(days=300))
        .sign(authority.enrollment.key, hashes.SHA256())
    )
    fake.answers.append(
        (200, {"status": "issued", "certificate_pem": wrong_ca.public_bytes(PEM).decode()})
    )
    with pytest.raises(bc.BoardError, match="Operating CA"):
        bc.collect(folder)


def test_collect_without_a_request_says_what_to_do(tmp_path, authority, fake):
    folder = expiring_board(tmp_path, authority, 20)
    with pytest.raises(bc.BoardError, match="run  renew"):
        bc.collect(folder)


def test_collect_reports_a_server_refusal(tmp_path, authority, fake):
    folder = expiring_board(tmp_path, authority, 20)
    asked(folder, authority, fake)
    fake.answers.append((404, {"detail": "Request not found"}))
    with pytest.raises(bc.BoardError, match="404"):
        bc.collect(folder)


def test_an_expired_board_checks_with_a_warning_not_an_error(tmp_path, authority):
    key = ec.generate_private_key(ec.SECP256R1())
    cert = device_certs.hand_made(
        authority.operating, "STG-000401", days=10, start_days=-50, key=key
    )
    folder = write_board(tmp_path / "board", authority, cert=cert, key=key)
    with pytest.raises(bc.BoardError, match="renew"):
        bc.load_board(folder)
    assert "expired" in bc.load_board(folder, allow_expired=True).warnings[0]

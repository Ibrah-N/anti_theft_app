"""Step 1.9: the board folder the simulator uses to prove who it is.

Everything here is about refusing a wrong or unsafe folder with a clear message, and about the
simulator only ever talking to staging.
"""

import datetime as dt
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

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

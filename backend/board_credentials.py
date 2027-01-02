# board_credentials.py  —  sits next to simulator.py and event_recorder.py  (step 1.9)
#
# What a real board holds on its chip, as files in one folder. The simulator uses exactly this and
# nothing else to prove who it is: NO password, NO shared key.
#
#   <board folder>/operating.pem   the operating certificate (our Operating CA signed it), then its CA
#   <board folder>/operating.key   the matching private key (never leaves this folder)
#   <board folder>/birth.pem       optional: the birth certificate, only for  --enroll
#   <board folder>/birth.key
#   <board folder>/operating.csr   optional: the certificate request sent by  --enroll
#
# Small tools you can run by hand (they need only the `cryptography` package):
#   python3 board_credentials.py check  --board ~/vigilx-test-board5
#   python3 board_credentials.py enroll --board ~/vigilx-test-board5
#   python3 board_credentials.py renew   --board ~/vigilx-test-board5   (step 1.10: ask for a new one)
#   python3 board_credentials.py collect --board ~/vigilx-test-board5   (step 1.10: install it)
#
# Background: docs/SIMULATOR.md, docs/DEVICE-API.md, docs/BROKER.md.

import argparse
import datetime as dt
import ipaddress
import json
import os
import re
import shutil
import ssl
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

SERIAL = re.compile(r"[A-Z]{3}-\d{6}")  # STG-000123 (staging) / AGS-000123 (production)
DEFAULT_HOST = "vigilx-staging.duckdns.org"
MQTT_PORT = 8894  # the broker's certificate door (staging)
DEVICE_PORT = 8444  # nginx: operating certificate -> /api/device/...
ENROLL_PORT = 8445  # nginx: birth certificate -> /api/device/enroll
EXPIRY_WARNING = dt.timedelta(days=30)
RENEW_WINDOW = dt.timedelta(days=60)  # the server accepts renewals in the last 60 days
NEXT = "next"  # folder holding a renewal in progress: next.key, next.csr, request.json


class BoardError(Exception):
    """Something is wrong with the board folder or the target. The message says what to do."""


@dataclass(frozen=True)
class Board:
    serial: str
    cert_file: Path
    key_file: Path
    not_after: dt.datetime
    warnings: tuple[str, ...] = ()


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        raise BoardError(f"cannot read {path} (is the board folder right?)") from None


def _leaf(pem: bytes, path: Path) -> x509.Certificate:
    try:
        return x509.load_pem_x509_certificates(pem)[0]
    except (ValueError, IndexError):
        raise BoardError(f"{path.name} does not hold a PEM certificate") from None


def _name(name: x509.Name) -> str:
    values = name.get_attributes_for_oid(NameOID.COMMON_NAME)
    return str(values[0].value) if len(values) == 1 else ""


def load_board(
    directory: str | Path,
    *,
    kind: str = "operating",
    now: dt.datetime | None = None,
    allow_expired: bool = False,
) -> Board:
    """Read and CHECK the board's certificate and key. Raises BoardError with a clear message."""
    folder = Path(directory).expanduser()
    if not folder.is_dir():
        raise BoardError(f"the board folder {folder} does not exist")
    cert_file, key_file = folder / f"{kind}.pem", folder / f"{kind}.key"
    cert = _leaf(_read(cert_file), cert_file)
    try:
        key = serialization.load_pem_private_key(_read(key_file), password=None)
    except (ValueError, TypeError):
        raise BoardError(f"{key_file.name} is not a PEM private key without a passphrase") from None

    serial = _name(cert.subject)
    if not SERIAL.fullmatch(serial):
        raise BoardError(f"the certificate's name {serial!r} is not a device serial")
    try:
        usage = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    except x509.ExtensionNotFound:
        usage = []
    if ExtendedKeyUsageOID.CLIENT_AUTH not in usage:
        raise BoardError("this is not a device (client) certificate")
    expected_ca = {"operating": "AGIES Operating CA", "birth": "AGIES Enrollment CA"}[kind]
    if not _name(cert.issuer).startswith(expected_ca):
        raise BoardError(f"{cert_file.name} was not issued by the {expected_ca}: wrong file?")

    public = serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    if key.public_key().public_bytes(*public) != cert.public_key().public_bytes(*public):
        raise BoardError(f"{key_file.name} does not belong to {cert_file.name}")

    now = now or dt.datetime.now(dt.UTC)
    if now < cert.not_valid_before_utc:
        raise BoardError("the certificate is not valid yet (is this computer's clock right?)")
    warnings = []
    if now >= cert.not_valid_after_utc:
        if not allow_expired:
            raise BoardError(
                f"the certificate expired on {cert.not_valid_after_utc:%Y-%m-%d}: a board needs a "
                "new operating certificate. Run:  python3 board_credentials.py renew --board <folder>"
            )
        warnings.append(f"the certificate expired on {cert.not_valid_after_utc:%Y-%m-%d}")
    elif cert.not_valid_after_utc - now < RENEW_WINDOW:
        warnings.append(
            "this certificate is in its renewal window: run  board_credentials.py renew"
        )
    if now < cert.not_valid_after_utc < now + EXPIRY_WARNING:
        warnings.append(f"the certificate expires on {cert.not_valid_after_utc:%Y-%m-%d}")
    if key_file.stat().st_mode & 0o077:
        warnings.append(f"{key_file.name} can be read by other users: run  chmod 600 {key_file}")
    return Board(serial, cert_file, key_file, cert.not_valid_after_utc, tuple(warnings))


def check_target(host: str) -> str:
    """The simulator talks to OUR staging server only (or to this computer, for tests).

    An exact list, not a pattern: a look-alike name such as vigilx-staging.duckdns.org.evil.com or
    another person's *-staging.duckdns.org must never qualify. Returns the host.
    """
    name = host.strip().lower().strip("[]")
    try:
        if ipaddress.ip_address(name).is_loopback:
            return host
    except ValueError:
        pass
    if name in ("localhost", DEFAULT_HOST):
        return host
    raise BoardError(
        f"{host!r} is not our staging server. The simulator only talks to {DEFAULT_HOST} "
        "(or this computer); only real boards talk to production"
    )


def configure_mqtt(client, board: Board, ca_file: str | Path | None = None) -> None:
    """Make a paho client present the board's certificate. No username, no password."""
    client.tls_set(
        ca_certs=str(ca_file) if ca_file else None,
        certfile=str(board.cert_file),
        keyfile=str(board.key_file),
        cert_reqs=ssl.CERT_REQUIRED,
        tls_version=ssl.PROTOCOL_TLS_CLIENT,
    )


def https_context(
    board: Board | None = None,
    ca_file: str | Path | None = None,
    *,
    cert_file: Path | None = None,
    key_file: Path | None = None,
) -> ssl.SSLContext:
    """A TLS setting that shows the board's certificate to nginx."""
    context = ssl.create_default_context(cafile=str(ca_file) if ca_file else None)
    cert, key = (board.cert_file, board.key_file) if board else (cert_file, key_file)
    if cert and key:
        context.load_cert_chain(str(cert), str(key))
    return context


def enroll(
    directory: str | Path,
    host: str = DEFAULT_HOST,
    *,
    port: int = ENROLL_PORT,
    ca_file: str | Path | None = None,
    now: dt.datetime | None = None,
) -> tuple[int, dict]:
    """Show the BIRTH certificate and ask for an operating certificate (operating.csr)."""
    board = load_board(directory, kind="birth", now=now)
    check_target(host)
    csr_file = Path(directory).expanduser() / "operating.csr"
    body = json.dumps({"csr_pem": _read(csr_file).decode("ascii", "replace")}).encode()
    request = urllib.request.Request(
        f"https://{host}:{port}/api/device/enroll",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    return _call(request, https_context(board, ca_file))


def _call(request: urllib.request.Request, context: ssl.SSLContext) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(request, context=context, timeout=20) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"detail": raw[:200].decode("utf-8", "replace")}


def _private_file(path: Path, data: bytes) -> None:
    """Create a file only the owner can read, and never overwrite silently."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def renew(
    directory: str | Path,
    host: str = DEFAULT_HOST,
    *,
    ca_file: str | Path | None = None,
    now: dt.datetime | None = None,
) -> tuple[int, dict]:
    """Ask for a NEW operating certificate, with a NEW key (a renewal never reuses a key).

    Still-valid operating certificate -> renewal, through the operating door.
    Expired or missing                -> re-enrollment, with the birth certificate.
    Running it again while a request is in progress just asks again with the same key.
    """
    check_target(host)
    folder = Path(directory).expanduser()
    board: Board | None = None
    try:
        board = load_board(folder, kind="operating", now=now)
    except BoardError as exc:
        if not (folder / "birth.pem").exists():
            raise BoardError(f"{exc}; and there is no birth.pem to fall back on") from None
    if board is not None:
        serial, kind, port, path, presenter = board.serial, "renewal", DEVICE_PORT, "renew", board
    else:
        birth = load_board(folder, kind="birth", now=now)
        serial, kind, port, path, presenter = (
            birth.serial,
            "enrollment",
            ENROLL_PORT,
            "enroll",
            birth,
        )

    work = folder / NEXT
    try:
        in_progress = json.loads((work / "request.json").read_text()).get("kind")
    except (OSError, ValueError, AttributeError):
        in_progress = None
    if in_progress not in (None, kind):
        shutil.rmtree(work)  # the way in changed (operating certificate expired): start clean
    work.mkdir(mode=0o700, exist_ok=True)
    key_file, csr_file, state_file = work / "next.key", work / "next.csr", work / "request.json"
    if not key_file.exists():
        key = ec.generate_private_key(ec.SECP256R1())
        csr = (
            x509.CertificateSigningRequestBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, serial)]))
            .sign(key, hashes.SHA256())
        )
        _private_file(
            key_file,
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
        )
        csr_file.write_bytes(csr.public_bytes(serialization.Encoding.PEM))
    body = json.dumps({"csr_pem": _read(csr_file).decode("ascii", "replace")}).encode()
    request = urllib.request.Request(
        f"https://{host}:{port}/api/device/{path}",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    status, answer = _call(request, https_context(presenter, ca_file))
    if status == 200 and "request_id" in answer:
        state_file.write_text(json.dumps({"request_id": answer["request_id"], "kind": kind}))
    return status, answer


def collect(
    directory: str | Path,
    host: str = DEFAULT_HOST,
    *,
    ca_file: str | Path | None = None,
    now: dt.datetime | None = None,
) -> tuple[str, str]:
    """Ask whether the factory has signed our request; if so, check it and install it.

    Returns ("pending", message) or ("installed", message). The old certificate and key are copied to
    <board folder>/previous/ first, and the new files replace the old ones only after every check.
    """
    check_target(host)
    folder = Path(directory).expanduser()
    work = folder / NEXT
    try:
        state = json.loads((work / "request.json").read_text())
        request_id, kind = int(state["request_id"]), str(state["kind"])
    except (OSError, ValueError, KeyError, TypeError):
        raise BoardError("no request in progress: run  renew  first") from None
    if kind == "renewal":
        presenter, port, path = load_board(folder, kind="operating", now=now), DEVICE_PORT, "renew"
    else:
        presenter, port, path = load_board(folder, kind="birth", now=now), ENROLL_PORT, "enroll"
    request = urllib.request.Request(f"https://{host}:{port}/api/device/{path}/{request_id}")
    status, answer = _call(request, https_context(presenter, ca_file))
    if status != 200:
        raise BoardError(f"the server answered {status}: {answer.get('detail', answer)}")
    if answer.get("status") != "issued" or not answer.get("certificate_pem"):
        return "pending", f"request {request_id} is {answer.get('status')}: not signed yet"

    pem = answer["certificate_pem"].encode("ascii")
    cert = _leaf(pem, Path("certificate"))
    key_file = work / "next.key"
    key = serialization.load_pem_private_key(_read(key_file), password=None)
    public = serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    if key.public_key().public_bytes(*public) != cert.public_key().public_bytes(*public):
        raise BoardError("the certificate is not for our new key: NOT installed")
    if _name(cert.subject) != presenter.serial:
        raise BoardError("the certificate is for a different board: NOT installed")
    if not _name(cert.issuer).startswith("AGIES Operating CA"):
        raise BoardError("the certificate was not issued by the Operating CA: NOT installed")
    now = now or dt.datetime.now(dt.UTC)
    if not cert.not_valid_before_utc - dt.timedelta(minutes=5) <= now < cert.not_valid_after_utc:
        raise BoardError("the certificate is not valid now: NOT installed")

    previous = folder / "previous"
    if (folder / "operating.pem").exists():
        previous.mkdir(mode=0o700, exist_ok=True)
        stamp = now.strftime("%Y%m%d-%H%M%S")
        for name in ("operating.pem", "operating.key"):
            if (folder / name).exists():
                shutil.copy2(folder / name, previous / f"{stamp}-{name}")
    new_pem, new_key = folder / "operating.pem.new", folder / "operating.key.new"
    for leftover in (new_pem, new_key):
        leftover.unlink(missing_ok=True)
    _private_file(new_key, _read(key_file))
    new_pem.write_bytes(pem)
    os.replace(new_key, folder / "operating.key")
    os.replace(new_pem, folder / "operating.pem")
    load_board(folder, kind="operating", now=now)  # proves the installed pair fits together
    shutil.rmtree(work)
    return "installed", f"installed: valid until {cert.not_valid_after_utc:%Y-%m-%d}"


def simulator_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="vigilX board simulator (a real board, certificate only)"
    )
    parser.add_argument(
        "--board", help="folder with operating.pem and operating.key (or set VIGILX_BOARD_DIR)"
    )
    return parser.parse_args(argv)


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check a board folder, or ask for an operating certificate."
    )
    parser.add_argument("action", choices=["check", "enroll", "renew", "collect"])
    parser.add_argument("--board", required=True)
    parser.add_argument("--host", default=DEFAULT_HOST)
    args = parser.parse_args(argv)
    try:
        if args.action == "check":
            board = load_board(args.board, allow_expired=True)
            print(f"OK: board {board.serial}, certificate valid until {board.not_after:%Y-%m-%d}")
            for warning in board.warnings:
                print(f"WARNING: {warning}")
            return 0
        if args.action == "collect":
            state, message = collect(args.board, args.host)
            print(message)
            return 0 if state == "installed" else 2
        if args.action == "renew":
            status, body = renew(args.board, args.host)
            print(f"STATUS {status} {json.dumps(body)[:300]}")
            return 0 if status == 200 else 1
        status, body = enroll(args.board, args.host)
        print(f"STATUS {status} {json.dumps(body)[:300]}")
        return 0 if status == 200 else 1
    except (BoardError, OSError, ssl.SSLError, urllib.error.URLError) as exc:
        print(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(_main())

"""Issue one device certificate: check the request, sign it, register it, then write it.

The order matters. The broker (step 1.5) will trust ANY certificate our Operating CA signed unless
it is revoked, so a signed-but-unregistered certificate would be a hole. Therefore:

    1. check everything we can without signing (request, CA, server, device state)
    2. sign in memory and write the result to a ".pending" file
    3. register the fingerprint with the server
    4. only if that succeeded, rename the file to its final name
    5. if registration failed, delete the pending file: the signed certificate is gone

Secrets: the CA passphrase and the factory password are typed on the terminal (hidden). Neither
goes on the command line or into an environment variable, a log, or a file.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pki"))
import pki  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from factory_client import Registry, RegistryError, urllib_transport  # noqa: E402

CONFIRM_WORD = "PRODUCTION"


class Prompts(Protocol):
    def secret(self, message: str) -> str: ...
    def text(self, message: str) -> str: ...


class TerminalPrompts:
    def secret(self, message: str) -> str:
        return getpass.getpass(message)

    def text(self, message: str) -> str:
        return input(message)


RegistryFactory = Callable[[str], Registry]


def _default_registry(url: str) -> Registry:
    return Registry(urllib_transport(url))


def _is_live(certificate: dict, now: datetime) -> bool:
    if certificate.get("revoked_at") is not None:
        return False
    return datetime.fromisoformat(certificate["not_after"]) > now


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sign one device certificate from its CSR and register it with the server."
    )
    parser.add_argument("--env", required=True, choices=pki.ENVIRONMENTS)
    parser.add_argument("--purpose", required=True, choices=[k.value for k in pki.CertKind])
    parser.add_argument("--csr", required=True, type=Path, help="the board's certificate request")
    parser.add_argument(
        "--api", required=True, help="server address, e.g. https://vigilx-staging.duckdns.org"
    )
    parser.add_argument("--email", help="factory account email (asked for if left out)")
    parser.add_argument(
        "--ca-dir",
        type=Path,
        help="folder with the CA files from step 1.2 (default: ~/vigilx-pki/<env>)",
    )
    parser.add_argument("--generation", type=int, default=1, help="CA generation (default 1)")
    parser.add_argument(
        "--out", type=Path, help="where to write the result (default: <ca-dir>/issued)"
    )
    return parser


def _confirm_production(env: str, prompts: Prompts) -> None:
    if env != "production":
        return
    print(
        "\n*** PRODUCTION ***\n"
        "This signs a certificate that real customer hardware will trust. Production issuing\n"
        "keys belong on the provisioning station (docs/PKI.md). If that is not where you are,\n"
        "stop now.\n"
    )
    if prompts.text(f"Type {CONFIRM_WORD} to continue: ").strip() != CONFIRM_WORD:
        raise pki.PkiError("not confirmed: nothing was signed")


def _append_log(path: Path, entry: dict) -> None:
    """A local line per issued certificate. No secrets; the server's audit log is the real record."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


def main(
    argv: Sequence[str] | None = None,
    prompts: Prompts | None = None,
    registry_factory: RegistryFactory | None = None,
) -> int:
    args = _parser().parse_args(argv)
    prompts = prompts or TerminalPrompts()
    registry_factory = registry_factory or _default_registry
    kind = pki.CertKind(args.purpose)
    ca_purpose = pki.SIGNED_BY[kind]
    try:
        return _issue(args, prompts, registry_factory, kind, ca_purpose)
    except (pki.PkiError, RegistryError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def _issue(args, prompts: Prompts, registry_factory: RegistryFactory, kind, ca_purpose) -> int:
    env: str = args.env
    _confirm_production(env, prompts)

    # 1. The request.
    request = pki.check_csr(args.csr.read_bytes(), env)

    # 2. The CA files: right environment, right kind, valid chain, not expired.
    ca_dir = (args.ca_dir or Path("~/vigilx-pki").expanduser() / env).expanduser()
    stem = f"{ca_purpose.value}-ca-g{args.generation}"
    ca_cert = pki.load_certificate(ca_dir / f"{stem}.crt")
    root_cert = pki.load_certificate(ca_dir / f"root-{ca_purpose.value}-ca.crt")
    if pki.environment_of(ca_cert) != env:
        raise pki.PkiError(f"{stem}.crt belongs to {pki.environment_of(ca_cert)!r}, not {env!r}")
    if pki.ca_purpose_of(ca_cert) is not ca_purpose:
        raise pki.PkiError(f"{stem}.crt is not an {ca_purpose.value} CA")
    report = pki.check_chain(root_cert, ca_cert)
    if not report.ok:
        raise pki.PkiError("the CA chain is not valid: " + "; ".join(report.problems))
    for warning in report.warnings:
        print(f"WARNING: {warning}")

    # 3. Where the result will go (and that we will not overwrite anything).
    out = pki.prepare_output_dir(args.out or ca_dir / "issued")
    final = out / f"{request.serial}-{kind.value}.pem"
    pending = out / f"{request.serial}-{kind.value}.pem.pending"
    for path in (final, pending):
        if path.exists():
            raise pki.PkiError(f"{path} already exists. Refusing to overwrite it.")

    # 4. The server: same environment as the CA, we are a factory account, the board is ready.
    registry = registry_factory(args.api)
    server_env = registry.server_environment()
    if server_env != env:
        raise pki.PkiError(
            f"the server at {args.api} is {server_env!r} but you asked for {env!r}. "
            "Stopping so a certificate for one environment is never registered in the other."
        )
    email = args.email or prompts.text("Factory account email: ").strip()
    registry.login(email, prompts.secret("Factory account password: "))
    device = registry.get_device(request.serial)
    if device is None:
        raise pki.PkiError(
            f"{request.serial} is not registered yet. Register it first (docs/FACTORY-API.md)."
        )
    if device["status"] != "manufactured":
        raise pki.PkiError(
            f"{request.serial} has status {device['status']!r}: certificates can only be issued "
            "to boards still being manufactured."
        )
    now = datetime.now(UTC)
    for existing in device["certificates"]:
        if existing["purpose"] == kind.value and _is_live(existing, now):
            raise pki.PkiError(
                f"{request.serial} already has a live {kind.value} certificate "
                f"(fingerprint ends ...{existing['fingerprint_sha256'][-8:]}). Nothing was signed."
            )

    # 5. Sign in memory. The CA key is opened last, as late as possible.
    ca_key = pki.load_private_key(
        ca_dir / f"{stem}.key", prompts.secret(f"{ca_purpose.value.capitalize()} CA passphrase: ")
    )
    cert = pki.sign_device_certificate(env, kind, request, ca_cert, ca_key)
    del ca_key
    fingerprint = pki.fingerprint(cert)

    # 6. Pending file, then register, then rename.
    bundle = cert.public_bytes(serialization.Encoding.PEM) + ca_cert.public_bytes(
        serialization.Encoding.PEM
    )
    pki._write_new(pending, bundle, 0o644)
    try:
        registry.register_certificate(
            request.serial,
            {
                "purpose": kind.value,
                "cert_serial": format(cert.serial_number, "x"),
                "fingerprint_sha256": fingerprint,
                "not_before": cert.not_valid_before_utc.isoformat(),
                "not_after": cert.not_valid_after_utc.isoformat(),
            },
        )
    except BaseException:
        pending.unlink(missing_ok=True)  # never leave a signed, unregistered certificate behind
        raise
    try:
        os.link(pending, final)  # fails instead of overwriting
        pending.unlink()
    except OSError as exc:
        raise pki.PkiError(
            f"the certificate IS registered (fingerprint {fingerprint}) but the file could not be "
            f"finalised: {exc}. The signed file is {pending}. Do not delete it; ask for help."
        ) from None

    try:
        _append_log(
            out / "issued.log",
            {
                "time": now.isoformat(timespec="seconds"),
                "serial": request.serial,
                "purpose": kind.value,
                "fingerprint": fingerprint,
                "env": env,
                "operator": email,
            },
        )
    except OSError as exc:
        print(f"WARNING: could not write issued.log: {exc}")

    print(f"\n{kind.value.capitalize()} certificate issued for {request.serial} ({env})")
    print(
        f"  valid       : {cert.not_valid_before_utc:%Y-%m-%d} to {cert.not_valid_after_utc:%Y-%m-%d}"
    )
    print(f"  fingerprint : {fingerprint}  (SHA-256, registered)")
    print(f"  file        : {final}  (the certificate followed by its issuing CA)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

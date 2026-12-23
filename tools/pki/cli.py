"""Command-line behaviour for the three PKI commands (kept here so tests can drive it).

The commands never take a passphrase from the command line or the environment: both end up in
shell history and process lists. They ask for it on the terminal (hidden), twice for a new one.
"""

from __future__ import annotations

import argparse
import getpass
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

import pki
from cryptography import x509

CONFIRM_WORD = "PRODUCTION"


class Prompts(Protocol):
    def secret(self, message: str) -> str: ...
    def text(self, message: str) -> str: ...


class TerminalPrompts:
    def secret(self, message: str) -> str:
        return getpass.getpass(message)

    def text(self, message: str) -> str:
        return input(message)


def _default_dir(env: str) -> Path:
    return Path("~/vigilx-pki").expanduser() / env


def _confirm_production(env: str, prompts: Prompts) -> None:
    if env != "production":
        return
    print(
        "\n*** PRODUCTION ***\n"
        "Production keys must be created on an OFFLINE computer, at the key ceremony, with the\n"
        "backups ready (docs/PKI.md). If this is not that moment, stop now.\n"
    )
    if prompts.text(f"Type {CONFIRM_WORD} to continue: ").strip() != CONFIRM_WORD:
        raise pki.PkiError("not confirmed: nothing was created")


def _new_passphrase(prompts: Prompts, what: str) -> str:
    first = prompts.secret(f"New passphrase for the {what} key: ")
    pki.check_passphrase(first)
    if prompts.secret("Type it again: ") != first:
        raise pki.PkiError("the two passphrases differ: nothing was created")
    return first


def _describe(label: str, cert: x509.Certificate, files: Sequence[Path]) -> None:
    print(f"\n{label}")
    print(f"  subject     : {cert.subject.rfc4514_string()}")
    print(
        f"  valid       : {cert.not_valid_before_utc:%Y-%m-%d} to {cert.not_valid_after_utc:%Y-%m-%d}"
    )
    print(f"  fingerprint : {pki.fingerprint(cert)}  (SHA-256)")
    for path in files:
        print(f"  file        : {path}")


def _parser(description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--env", required=True, choices=pki.ENVIRONMENTS)
    parser.add_argument("--out", type=Path, help="output folder (default: ~/vigilx-pki/<env>)")
    return parser


def create_root_main(argv: Sequence[str] | None = None, prompts: Prompts | None = None) -> int:
    args = _parser("Create the root CA for one environment.").parse_args(argv)
    prompts = prompts or TerminalPrompts()
    try:
        _confirm_production(args.env, prompts)
        out = pki.prepare_output_dir(args.out or _default_dir(args.env))
        key_path, cert_path = out / "root-ca.key", out / "root-ca.crt"
        for path in (key_path, cert_path):
            if path.exists():
                raise pki.PkiError(f"{path} already exists. Refusing to overwrite it.")
        passphrase = _new_passphrase(prompts, "root CA")

        key = pki.new_private_key()
        cert = pki.create_root(args.env, key)
        pki.write_private_key(key_path, key, passphrase)
        pki.write_certificate(cert_path, cert)
    except pki.PkiError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    _describe(f"Root CA created ({args.env})", cert, [cert_path, key_path])
    print(
        "\nNEXT: copy root-ca.key to TWO encrypted USB sticks stored in two places, then keep it\n"
        "off every networked computer. The .crt file is public and may be shared."
    )
    return 0


def create_issuing_main(argv: Sequence[str] | None = None, prompts: Prompts | None = None) -> int:
    parser = _parser(
        "Create an enrollment or operating CA, signed by the root of the same environment."
    )
    parser.add_argument("--purpose", required=True, choices=["enrollment", "operating"])
    parser.add_argument(
        "--generation", type=int, default=1, help="1 for the first, 2 for its replacement, ..."
    )
    args = parser.parse_args(argv)
    prompts = prompts or TerminalPrompts()
    purpose = pki.Purpose(args.purpose)
    try:
        _confirm_production(args.env, prompts)
        out = pki.prepare_output_dir(args.out or _default_dir(args.env))
        stem = f"{purpose.value}-ca-g{args.generation}"
        key_path, cert_path, chain_path = (
            out / f"{stem}.key",
            out / f"{stem}.crt",
            out / f"{stem}-chain.pem",
        )
        for path in (key_path, cert_path, chain_path):
            if path.exists():
                raise pki.PkiError(f"{path} already exists. Refusing to overwrite it.")

        root_cert = pki.load_certificate(out / "root-ca.crt")
        root_key = pki.load_private_key(out / "root-ca.key", prompts.secret("Root CA passphrase: "))
        passphrase = _new_passphrase(prompts, f"{purpose.value} CA")

        key = pki.new_private_key()
        cert = pki.create_issuing(
            args.env, purpose, key, root_cert, root_key, generation=args.generation
        )
        pki.write_private_key(key_path, key, passphrase)
        pki.write_certificate(cert_path, cert)
        pki.write_chain(chain_path, cert, root_cert)
    except (pki.PkiError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    _describe(
        f"{purpose.value.capitalize()} CA G{args.generation} created ({args.env})",
        cert,
        [cert_path, chain_path, key_path],
    )
    print(
        "\nNEXT: keep the .key on the machine that will sign device certificates (staging: your Mac;\n"
        "production: the provisioning station, ideally on a hardware token). The root key goes back offline."
    )
    return 0


def verify_main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check that an issuing CA is valid under a root CA."
    )
    parser.add_argument("--root", required=True, type=Path, help="root-ca.crt")
    parser.add_argument(
        "--issuing", required=True, type=Path, help="an enrollment-ca-gN.crt or operating-ca-gN.crt"
    )
    args = parser.parse_args(argv)
    try:
        root = pki.load_certificate(args.root)
        issuing = pki.load_certificate(args.issuing)
    except (pki.PkiError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    report = pki.check_chain(root, issuing)
    for label, cert in (("Root", root), ("Issuing CA", issuing)):
        print(f"{label}: {cert.subject.rfc4514_string()}")
        print(
            f"  valid {cert.not_valid_before_utc:%Y-%m-%d} to {cert.not_valid_after_utc:%Y-%m-%d}"
        )
        print(f"  SHA-256 {pki.fingerprint(cert)}")
    for warning in report.warnings:
        print(f"WARNING: {warning}")
    for problem in report.problems:
        print(f"PROBLEM: {problem}")
    print("\nCHAIN OK" if report.ok else "\nCHAIN NOT VALID")
    return 0 if report.ok else 1

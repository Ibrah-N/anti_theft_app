"""Sign and publish a revocation list (step 1.6b).

The server cannot sign: only this computer holds the Operating CA key. Run this (a) after you
revoke or retire anything that must stop at the broker's front door right now, and (b) at least
once a week, so the list never runs out (a list has a 60-day life; the broker refuses everything
if it expires).

    1. check the CA files and that the server is the right environment
    2. ask the server which certificates are revoked, and compare clocks
    3. sign a list in memory with the Operating CA key (passphrase typed, hidden)
    4. check our own list with the same code the server and broker use
    5. save a copy in <ca-dir>/crl/ (public data), then upload it

Secrets: the CA passphrase and the factory password are typed on the terminal only.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pki"))
import crl  # noqa: E402
import pki  # noqa: E402
from factory_client import Registry, RegistryError, urllib_transport  # noqa: E402
from issuer import CONFIRM_WORD, Prompts, TerminalPrompts  # noqa: E402

MAX_CLOCK_SKEW = timedelta(seconds=60)

RegistryFactory = Callable[[str], Registry]


def _default_registry(url: str) -> Registry:
    return Registry(urllib_transport(url))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sign the list of revoked operating certificates and upload it to the server."
    )
    parser.add_argument("--env", required=True, choices=pki.ENVIRONMENTS)
    parser.add_argument("--api", required=True, help="e.g. https://vigilx-staging.duckdns.org")
    parser.add_argument("--email", help="factory account email (asked for if left out)")
    parser.add_argument(
        "--ca-dir",
        type=Path,
        help="folder with the CA files (default: ~/vigilx-pki/<env>)",
    )
    parser.add_argument("--generation", type=int, default=1, help="Operating CA generation")
    parser.add_argument(
        "--validity-days",
        type=int,
        default=crl.DEFAULT_VALIDITY_DAYS,
        help=f"how long the list stays valid (default {crl.DEFAULT_VALIDITY_DAYS})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would be signed; sign and upload nothing",
    )
    return parser


def _confirm_production(env: str, prompts: Prompts) -> None:
    if env != "production":
        return
    print(
        "\n*** PRODUCTION ***\n"
        "This signs the list that decides which real customer boards the broker turns away.\n"
        "The Operating CA key belongs on the provisioning station (docs/PKI.md).\n"
    )
    if prompts.text(f"Type {CONFIRM_WORD} to continue: ").strip() != CONFIRM_WORD:
        raise pki.PkiError("not confirmed: nothing was signed")


def main(
    argv: Sequence[str] | None = None,
    prompts: Prompts | None = None,
    registry_factory: RegistryFactory | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> int:
    args = _parser().parse_args(argv)
    try:
        return _publish(
            args,
            prompts or TerminalPrompts(),
            registry_factory or _default_registry,
            now_fn or (lambda: datetime.now(UTC)),
        )
    except (pki.PkiError, crl.CrlError, RegistryError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def _publish(args, prompts: Prompts, registry_factory: RegistryFactory, now_fn) -> int:
    env: str = args.env
    _confirm_production(env, prompts)

    # 1. The CA files: right environment, right tree, valid chain.
    ca_dir = (args.ca_dir or Path("~/vigilx-pki").expanduser() / env).expanduser()
    stem = f"operating-ca-g{args.generation}"
    ca_cert = pki.load_certificate(ca_dir / f"{stem}.crt")
    root_cert = pki.load_certificate(ca_dir / "root-operating-ca.crt")
    if pki.environment_of(ca_cert) != env:
        raise pki.PkiError(f"{stem}.crt belongs to {pki.environment_of(ca_cert)!r}, not {env!r}")
    if pki.ca_purpose_of(ca_cert) is not pki.Purpose.OPERATING:
        raise pki.PkiError(f"{stem}.crt is not an operating CA")
    report = pki.check_chain(root_cert, ca_cert)
    if not report.ok:
        raise pki.PkiError("the CA chain is not valid: " + "; ".join(report.problems))
    for warning in report.warnings:
        print(f"WARNING: {warning}")
    out_dir = pki.prepare_output_dir(ca_dir / "crl")

    # 2. The server: the right environment, our account, and a clock we agree with.
    registry = registry_factory(args.api)
    server_env = registry.server_environment()
    if server_env != env:
        raise pki.PkiError(
            f"the server at {args.api} is {server_env!r} but you asked for {env!r}. Stopping."
        )
    email = args.email or prompts.text("Factory account email: ").strip()
    registry.login(email, prompts.secret("Factory account password: "))
    revoked = registry.revoked_certificates()
    if revoked["skipped_invalid"]:
        raise pki.PkiError(
            f"{revoked['skipped_invalid']} revoked certificate(s) were registered with a number "
            "that cannot go on a list. Nothing was signed; this needs a developer."
        )
    server_time = datetime.fromisoformat(revoked["generated_at"])
    now = now_fn()
    skew = abs(now - server_time)
    if skew > MAX_CLOCK_SKEW:
        raise pki.PkiError(
            f"this computer's clock differs from the server's by {int(skew.total_seconds())} s "
            "(limit 60). A list signed now would be rejected or misdated. Fix the clock first."
        )

    entries = [
        crl.RevokedEntry(int(item["cert_serial"], 16), datetime.fromisoformat(item["revoked_at"]))
        for item in revoked["certificates"]
    ]
    print(f"\n{len(entries)} revoked certificate(s) will be on the list ({env}).")
    if args.dry_run:
        for item in revoked["certificates"]:
            print(f"  {item['device_serial']}  certificate {item['cert_serial']}")
        print("\nDry run: nothing was signed or uploaded.")
        return 0

    # 3. Sign. The key is opened as late as possible and dropped straight after.
    ca_key = pki.load_private_key(
        ca_dir / f"{stem}.key", prompts.secret("Operating CA passphrase: ")
    )
    pem = crl.build_crl(ca_cert, ca_key, entries, now=now, validity_days=args.validity_days)
    del ca_key

    # 4. Check our own work with the code everyone else uses.
    info = crl.verify_crl(pem, [ca_cert], now=now)
    if info.revoked != {e.serial for e in entries}:
        raise pki.PkiError("internal check failed: the signed list does not match; not uploading")

    # 5. Keep a copy (public data), then upload.
    copy = out_dir / f"{stem}-{info.number}.crl.pem"
    pki._write_new(copy, pem, 0o644)
    result = registry.upload_crl(pem.decode())

    print(f"\nRevocation list published ({env})")
    print(f"  number      : {result['number']}")
    print(f"  revoked     : {result['revoked_count']} certificate(s)")
    print(f"  valid until : {info.next_update:%Y-%m-%d %H:%M} UTC")
    print(f"  copy        : {copy}")
    print("  Run this again at least once a week.")
    return 0

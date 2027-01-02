"""Sign every waiting certificate request in one go (step 1.10).

Boards ask for a new operating certificate when their old one is close to expiry (renewal) or gone
(re-enrollment). Requests wait on the server. Run this on the provisioning computer, like the weekly
revocation list: about once a week, and always before a board's certificate would run out.

    1. check the CA files and that the server is the right environment
    2. list the waiting requests; re-check each one with the SAME rules the server uses
    3. show a table and ask for a yes
    4. sign with the Operating CA key (passphrase typed once, hidden)
    5. hand each certificate to the server, which checks it completely before recording it
    6. only certificates the server accepted are written to disk (public data) and logged

A certificate the server refuses is thrown away: it never reaches disk, so there is no signed-but-
unregistered certificate lying around (the broker trusts anything our CA signed that is not revoked).
Secrets: the CA passphrase and the factory password are typed on the terminal only.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pki"))
import pki  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from factory_client import Registry, RegistryError, urllib_transport  # noqa: E402
from issuer import CONFIRM_WORD, Prompts, TerminalPrompts, _append_log  # noqa: E402

SIGNABLE_STATUSES = {"unclaimed", "active"}  # stolen / retired / manufactured boards get nothing

RegistryFactory = Callable[[str], Registry]


def _default_registry(url: str) -> Registry:
    return Registry(urllib_transport(url))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sign all waiting certificate requests (renewals and re-enrollments)."
    )
    parser.add_argument("--env", required=True, choices=pki.ENVIRONMENTS)
    parser.add_argument("--api", required=True, help="e.g. https://vigilx-staging.duckdns.org")
    parser.add_argument("--email", help="factory account email (asked for if left out)")
    parser.add_argument("--ca-dir", type=Path, help="default: ~/vigilx-pki/<env>")
    parser.add_argument("--generation", type=int, default=1, help="Operating CA generation")
    parser.add_argument(
        "--dry-run", action="store_true", help="show what would be signed; sign nothing"
    )
    return parser


def _confirm_production(env: str, prompts: Prompts) -> None:
    if env != "production":
        return
    print(
        "\n*** PRODUCTION ***\n"
        "This signs certificates that real customer hardware will trust. The Operating CA key\n"
        "belongs on the provisioning station (docs/PKI.md).\n"
    )
    if prompts.text(f"Type {CONFIRM_WORD} to continue: ").strip() != CONFIRM_WORD:
        raise pki.PkiError("not confirmed: nothing was signed")


def _screen(item: dict, env: str) -> tuple[pki.CheckedRequest | None, str]:
    """Same checks the server did, repeated here so a bad request is never signed."""
    if item["device_status"] not in SIGNABLE_STATUSES:
        return None, f"board is {item['device_status']}: refused"
    try:
        request = pki.check_csr(item["csr_pem"].encode(), env)
    except pki.PkiError as exc:
        return None, f"bad request: {exc}"
    if request.serial != item["serial"]:
        return None, "the request names a different board: refused"
    return request, "ok"


def main(
    argv: Sequence[str] | None = None,
    prompts: Prompts | None = None,
    registry_factory: RegistryFactory | None = None,
) -> int:
    args = _parser().parse_args(argv)
    try:
        return _run(args, prompts or TerminalPrompts(), registry_factory or _default_registry)
    except (pki.PkiError, RegistryError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def _run(args, prompts: Prompts, registry_factory: RegistryFactory) -> int:
    env: str = args.env
    _confirm_production(env, prompts)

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

    registry = registry_factory(args.api)
    server_env = registry.server_environment()
    if server_env != env:
        raise pki.PkiError(
            f"the server at {args.api} is {server_env!r} but you asked for {env!r}. Stopping."
        )
    email = args.email or prompts.text("Factory account email: ").strip()
    registry.login(email, prompts.secret("Factory account password: "))

    waiting = registry.waiting_requests()
    if not waiting:
        print("\nNo requests are waiting. Nothing to do.")
        return 0

    plan: list[tuple[dict, pki.CheckedRequest]] = []
    print(f"\n{len(waiting)} request(s) waiting ({env}):\n")
    print(f"  {'id':>5}  {'board':<12} {'kind':<11} {'board status':<12} {'asked':<17} verdict")
    for item in waiting:
        request, verdict = _screen(item, env)
        asked = str(item["created_at"])[:16].replace("T", " ")
        print(
            f"  {item['request_id']:>5}  {item['serial']:<12} {item['kind']:<11} "
            f"{item['device_status']:<12} {asked:<17} {verdict}"
        )
        if request is not None:
            plan.append((item, request))
    if not plan:
        print("\nNothing can be signed.")
        return 0
    if args.dry_run:
        print(f"\nDry run: {len(plan)} would be signed; nothing was signed.")
        return 0

    if prompts.text(f"\nSign {len(plan)} certificate(s)? Type yes: ").strip().lower() != "yes":
        print("Nothing was signed.")
        return 0

    out = pki.prepare_output_dir(ca_dir / "issued")
    ca_key = pki.load_private_key(
        ca_dir / f"{stem}.key", prompts.secret("Operating CA passphrase: ")
    )
    done = failed = 0
    for item, request in plan:
        cert = pki.sign_device_certificate(env, pki.CertKind.OPERATING, request, ca_cert, ca_key)
        bundle = cert.public_bytes(serialization.Encoding.PEM) + ca_cert.public_bytes(
            serialization.Encoding.PEM
        )
        try:
            # The server gets the certificate only (not the CA): it holds the CA files itself.
            registry.hand_back(
                item["request_id"], cert.public_bytes(serialization.Encoding.PEM).decode()
            )
        except RegistryError as exc:
            failed += 1
            print(f"  FAILED  {item['serial']} (request {item['request_id']}): {exc}")
            continue  # the certificate is simply dropped; nothing was written
        fingerprint = pki.fingerprint(cert)
        path = out / f"{item['serial']}-operating-{cert.serial_number:x}.pem"
        try:
            pki._write_new(path, bundle, 0o644)
            _append_log(
                out / "issued.log",
                {
                    "time": datetime.now(UTC).isoformat(timespec="seconds"),
                    "serial": item["serial"],
                    "purpose": "operating",
                    "request_id": item["request_id"],
                    "kind": item["kind"],
                    "fingerprint": fingerprint,
                    "env": env,
                    "operator": email,
                },
            )
        except (OSError, pki.PkiError) as exc:
            print(f"  WARNING: {item['serial']} was issued but the copy was not saved: {exc}")
        done += 1
        print(
            f"  OK      {item['serial']} request {item['request_id']}: valid until "
            f"{cert.not_valid_after_utc:%Y-%m-%d}, fingerprint ...{fingerprint[-8:]}"
        )
    del ca_key
    print(f"\nSigned and recorded: {done}. Failed: {failed}.")
    print("Boards collect their certificates on their own; nothing else to do.")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

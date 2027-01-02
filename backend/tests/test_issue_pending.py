"""Step 1.10: the batch signing tool (tools/provision/issue_pending.py) against the real API."""

import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app.core.config import settings
from app.models.device import Device, DeviceCertificate
from app.models.enrollment_request import EnrollmentRequest
from app.models.user import UserRole
from tests import device_certs
from tests.conftest import TEST_PASSWORD, auth_headers_for
from tests.test_issue_cert import PHRASE, FakePrompts, make_ca_dir

TOOLS = Path(__file__).resolve().parents[2] / "tools"
for sub in ("pki", "provision"):
    sys.path.insert(0, str(TOOLS / sub))
import factory_client  # noqa: E402
import issue_pending  # noqa: E402


@pytest.fixture
def cas(tmp_path) -> Path:
    return make_ca_dir(tmp_path / "cas" / "staging")


@pytest.fixture
def server(client, db, make_user, monkeypatch, tmp_path, cas):
    monkeypatch.setattr(settings, "ENVIRONMENT", "staging")
    trust = tmp_path / "operating-trust.pem"
    trust.write_bytes(
        b"".join(
            x509.load_pem_x509_certificate((cas / n).read_bytes()).public_bytes(
                serialization.Encoding.PEM
            )
            for n in ("root-operating-ca.crt", "operating-ca-g1.crt")
        )
    )
    monkeypatch.setattr(settings, "OPERATING_TRUST_FILE", str(trust))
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
        registry = staticmethod(lambda _url: factory_client.Registry(transport))

        def ask(self, serial, *, status="active", kind="renewal"):
            device = db.query(Device).filter_by(serial=serial).first()
            if device is None:
                device = Device(serial=serial, hardware_revision="A", status=status)
                db.add(device)
                db.flush()
            key = ec.generate_private_key(ec.SECP256R1())
            csr = device_certs.csr_pem(serial, key)
            from app.services.enrollment import check_csr  # noqa: PLC0415

            _, key_hash = check_csr(csr, serial)
            row = EnrollmentRequest(
                device_id=device.id,
                birth_cert_fingerprint="a" * 64,
                public_key_fingerprint=key_hash,
                csr_pem=csr,
                kind=kind,
                status="pending",
            )
            db.add(row)
            db.commit()
            return row

        headers = staticmethod(lambda: auth_headers_for(factory))

    return Server()


def run(server, cas, *, texts=("yes",), extra=(), phrase=PHRASE):
    argv = [
        "--env", "staging", "--api", "https://staging.invalid", "--email", server.email,
        "--ca-dir", str(cas), *extra,
    ]  # fmt: skip
    prompts = FakePrompts(secrets=[TEST_PASSWORD, phrase], texts=list(texts))
    return issue_pending.main(argv, prompts, server.registry)


def test_it_signs_everything_waiting_and_the_server_records_it(server, cas, db, capsys):
    a = server.ask("STG-000401")
    b = server.ask("STG-000402", kind="enrollment")
    assert run(server, cas) == 0
    assert "Signed and recorded: 2. Failed: 0." in capsys.readouterr().out
    for row in (a, b):
        db.refresh(row)
        assert row.status == "issued" and row.certificate_pem
    assert db.query(DeviceCertificate).filter_by(purpose="operating").count() == 2
    files = sorted((cas / "issued").glob("STG-*-operating-*.pem"))
    assert len(files) == 2 and all(f.stat().st_mode & 0o777 == 0o644 for f in files)
    assert (cas / "issued" / "issued.log").read_text().count("\n") == 2


def test_the_certificate_on_disk_is_the_one_the_server_holds(server, cas, db):
    row = server.ask("STG-000401")
    assert run(server, cas) == 0
    db.refresh(row)
    (file,) = (cas / "issued").glob("STG-000401-operating-*.pem")
    first = x509.load_pem_x509_certificates(file.read_bytes())[0]
    assert first == x509.load_pem_x509_certificate(row.certificate_pem.encode())


def test_nothing_waiting_is_fine(server, cas, capsys):
    assert run(server, cas, texts=()) == 0
    assert "No requests are waiting" in capsys.readouterr().out


def test_dry_run_signs_nothing(server, cas, db, capsys):
    row = server.ask("STG-000401")
    assert run(server, cas, texts=(), extra=["--dry-run"]) == 0
    db.refresh(row)
    assert row.status == "pending" and not (cas / "issued").exists()
    assert "Dry run" in capsys.readouterr().out


def test_answering_no_signs_nothing(server, cas, db):
    row = server.ask("STG-000401")
    assert run(server, cas, texts=("no",)) == 0
    db.refresh(row)
    assert row.status == "pending"


@pytest.mark.parametrize("status", ["stolen", "retired", "manufactured"])
def test_boards_that_must_not_get_certificates_are_skipped(server, cas, db, status, capsys):
    row = server.ask("STG-000401", status=status)
    assert run(server, cas, texts=()) == 0  # nothing signable: never even asks
    db.refresh(row)
    assert row.status == "pending"
    assert f"board is {status}" in capsys.readouterr().out


def test_a_wrong_passphrase_signs_nothing(server, cas, db):
    row = server.ask("STG-000401")
    assert run(server, cas, phrase="not-the-phrase-0000") == 1
    db.refresh(row)
    assert row.status == "pending" and not list((cas / "issued").glob("*.pem"))


def test_a_refusal_by_the_server_leaves_no_file_and_does_not_stop_the_rest(server, cas, db, capsys):
    bad = server.ask("STG-000401")
    good = server.ask("STG-000402")
    bad.status = "superseded"  # the server will say "not waiting"
    db.commit()
    # the list only shows pending ones, so make the server refuse at hand-back time instead
    bad.status = "pending"
    db.commit()
    original = factory_client.Registry.hand_back

    def flaky(self, request_id, pem):
        if request_id == bad.id:
            raise factory_client.RegistryError("simulated refusal")
        return original(self, request_id, pem)

    factory_client.Registry.hand_back = flaky
    try:
        assert run(server, cas) == 1
    finally:
        factory_client.Registry.hand_back = original
    out = capsys.readouterr().out
    assert "FAILED  STG-000401" in out and "Signed and recorded: 1. Failed: 1." in out
    assert [f.name.split("-operating")[0] for f in (cas / "issued").glob("STG-*.pem")] == [
        "STG-000402"
    ]
    db.refresh(good)
    assert good.status == "issued"


def test_the_wrong_environment_is_refused(server, cas, monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    server.ask("STG-000401")
    assert run(server, cas, texts=()) == 1


def test_production_asks_for_the_word(server, cas):
    argv = ["--env", "production", "--api", "https://x.invalid", "--ca-dir", str(cas)]
    prompts = FakePrompts(texts=["nope"])
    assert issue_pending.main(argv, prompts, server.registry) == 1

"""Step 1.6b: the signing tool (tools/provision/publish_crl.py) against the real API."""

import datetime as dt
import hashlib
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from app.core.config import settings
from app.models.crl_publication import CrlPublication
from app.models.device import Device, DeviceCertificate
from app.models.user import UserRole
from tests.conftest import TEST_PASSWORD, auth_headers_for
from tests.test_issue_cert import PHRASE, FakePrompts, make_ca_dir

TOOLS = Path(__file__).resolve().parents[2] / "tools"
for sub in ("pki", "provision"):
    sys.path.insert(0, str(TOOLS / sub))
import crl  # noqa: E402
import factory_client  # noqa: E402
import publisher  # noqa: E402


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@pytest.fixture
def cas(tmp_path) -> Path:
    return make_ca_dir(tmp_path / "cas" / "staging")


@pytest.fixture
def server(client, db, make_user, monkeypatch, tmp_path, cas):
    monkeypatch.setattr(settings, "ENVIRONMENT", "staging")
    trust = tmp_path / "operating-trust.pem"
    trust.write_bytes(
        b"".join(
            x509.load_pem_x509_certificate((cas / name).read_bytes()).public_bytes(
                serialization.Encoding.PEM
            )
            for name in ("root-operating-ca.crt", "operating-ca-g1.crt")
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

        def revoke(self, device_serial, cert_serial):
            device = Device(serial=device_serial, hardware_revision="A", status="active")
            db.add(device)
            db.flush()
            db.add(
                DeviceCertificate(
                    device_id=device.id,
                    purpose="operating",
                    cert_serial=cert_serial,
                    fingerprint_sha256=hashlib.sha256(cert_serial.encode()).hexdigest(),
                    not_before=now() - dt.timedelta(days=3),
                    not_after=now() + dt.timedelta(days=300),
                    revoked_at=now() - dt.timedelta(hours=1),
                    revoke_reason="test",
                )
            )
            db.commit()

        def headers(self):
            return auth_headers_for(factory)

    return Server()


def run(server, cas, *, extra=(), env="staging", password=TEST_PASSWORD, phrase=PHRASE, **kwargs):
    argv = [
        "--env", env, "--api", "https://staging.invalid", "--email", server.email,
        "--ca-dir", str(cas), *extra,
    ]  # fmt: skip
    prompts = kwargs.pop("prompts", None) or FakePrompts(secrets=[password, phrase])
    return publisher.main(argv, prompts, server.registry, **kwargs)


def test_it_signs_uploads_and_keeps_a_public_copy(server, cas, db, capsys):
    server.revoke("STG-000001", "abc123")
    server.revoke("STG-000002", "abc124")
    assert run(server, cas) == 0
    row = db.query(CrlPublication).one()
    assert row.revoked_count == 2
    copies = list((cas / "crl").glob("operating-ca-g1-*.crl.pem"))
    assert len(copies) == 1 and copies[0].stat().st_mode & 0o777 == 0o644
    assert copies[0].read_text().strip() == row.pem.strip()
    assert "Run this again at least once a week" in capsys.readouterr().out


def test_the_list_it_signs_names_exactly_the_revoked_certificates(server, cas, db):
    server.revoke("STG-000001", "abc123")
    assert run(server, cas) == 0
    parsed = x509.load_pem_x509_crl(db.query(CrlPublication).one().pem.encode())
    assert [r.serial_number for r in parsed] == [0xABC123]


def test_an_empty_list_is_fine(server, cas, db):
    assert run(server, cas) == 0
    assert db.query(CrlPublication).one().revoked_count == 0


def test_a_second_run_makes_a_newer_list(server, cas, db):
    assert run(server, cas, now_fn=lambda: now() - dt.timedelta(seconds=30)) == 0
    assert run(server, cas) == 0
    numbers = sorted(r.crl_number for r in db.query(CrlPublication))
    assert len(numbers) == 2 and numbers[0] < numbers[1]
    assert len(list((cas / "crl").glob("*.crl.pem"))) == 2  # nothing overwritten


def test_dry_run_signs_and_uploads_nothing_and_never_asks_for_the_passphrase(
    server, cas, db, capsys
):
    server.revoke("STG-000001", "abc123")
    prompts = FakePrompts(secrets=[TEST_PASSWORD])  # a second secret request would raise
    assert run(server, cas, extra=["--dry-run"], prompts=prompts) == 0
    assert db.query(CrlPublication).count() == 0
    assert not list((cas / "crl").glob("*.pem"))
    assert "STG-000001" in capsys.readouterr().out


def test_a_wrong_ca_passphrase_changes_nothing(server, cas, db, capsys):
    assert run(server, cas, phrase="-".join(["not", "the", "phrase", "0123"])) == 1
    assert db.query(CrlPublication).count() == 0
    assert not list((cas / "crl").glob("*.pem"))
    assert "ERROR" in capsys.readouterr().err


def test_a_server_of_another_environment_is_refused_before_any_secret_is_asked(
    server, tmp_path, capsys
):
    other = make_ca_dir(tmp_path / "prodcas", env="production")
    prompts = FakePrompts(texts=[publisher.CONFIRM_WORD])  # a secret request would raise
    assert run(server, other, env="production", prompts=prompts) == 1
    assert "is 'staging' but you asked for 'production'" in capsys.readouterr().err


def test_ca_files_of_the_wrong_environment_are_refused(server, tmp_path, capsys):
    other = make_ca_dir(tmp_path / "prodcas", env="production")
    assert run(server, other, prompts=FakePrompts()) == 1
    assert "belongs to 'production'" in capsys.readouterr().err


def test_production_needs_the_word_typed(server, tmp_path, capsys):
    other = make_ca_dir(tmp_path / "prodcas", env="production")
    prompts = FakePrompts(texts=["yes"])
    assert run(server, other, env="production", prompts=prompts) == 1
    assert "not confirmed" in capsys.readouterr().err


def test_a_clock_that_disagrees_with_the_server_stops_the_tool(server, cas, db, capsys):
    ahead = lambda: now() + dt.timedelta(minutes=5)  # noqa: E731
    prompts = FakePrompts(secrets=[TEST_PASSWORD])
    assert run(server, cas, now_fn=ahead, prompts=prompts) == 1
    assert "clock differs" in capsys.readouterr().err
    assert db.query(CrlPublication).count() == 0


def test_a_certificate_number_that_cannot_be_listed_stops_the_tool(server, cas, db, capsys):
    server.revoke("STG-000001", "not-hex")
    prompts = FakePrompts(secrets=[TEST_PASSWORD])
    assert run(server, cas, prompts=prompts) == 1
    assert "cannot go on a list" in capsys.readouterr().err


def test_a_user_without_the_factory_role_is_refused(server, cas, make_user, capsys):
    plain = make_user(role=UserRole.USER.value)
    server.email = plain.email
    assert run(server, cas, prompts=FakePrompts(secrets=[TEST_PASSWORD])) == 1
    assert "ERROR" in capsys.readouterr().err


def test_the_server_not_trusting_this_ca_is_reported_not_hidden(
    server, cas, db, monkeypatch, tmp_path, capsys
):
    stranger = make_ca_dir(tmp_path / "stranger" / "staging")
    trust = tmp_path / "stranger-trust.pem"
    trust.write_bytes((stranger / "operating-ca-g1.crt").read_bytes())
    monkeypatch.setattr(settings, "OPERATING_TRUST_FILE", str(trust))
    assert run(server, cas) == 1
    assert "signature" in capsys.readouterr().err
    assert db.query(CrlPublication).count() == 0


def test_the_signed_list_passes_the_shared_checker_and_a_longer_life_is_honoured(server, cas, db):
    assert run(server, cas, extra=["--validity-days", "30"]) == 0
    row = db.query(CrlPublication).one()
    assert 29 <= (row.next_update - now()).days <= 30
    assert crl.verify_crl(
        row.pem.encode(),
        [x509.load_pem_x509_certificate((cas / "operating-ca-g1.crt").read_bytes())],
        now=now(),
    )

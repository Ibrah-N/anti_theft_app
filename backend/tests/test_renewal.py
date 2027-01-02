"""Step 1.10: renewal and re-enrollment.

A board asks for a new operating certificate (with its birth certificate, or with an operating
certificate that is in its last 60 days). The factory signs waiting requests in batches and hands each
certificate back; the server checks it completely before recording it, and the board collects it.
All certificates here are real, made by the real signing code.
"""

from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app.core.config import settings
from app.models.audit_event import AuditEvent
from app.models.device import CertificatePurpose, Device, DeviceCertificate
from app.models.enrollment_request import EnrollmentRequest
from app.models.user import UserRole
from app.services import board_gate
from tests import device_certs
from tests.conftest import auth_headers_for
from tests.test_device_api import BIRTH, OP, register

SERIAL = "STG-000301"
PEM = serialization.Encoding.PEM


@pytest.fixture
def authority(tmp_path, monkeypatch):
    authority = device_certs.Authority(tmp_path)
    monkeypatch.setattr(settings, "OPERATING_TRUST_FILE", str(authority.operating_trust))
    monkeypatch.setattr(settings, "ENROLLMENT_TRUST_FILE", str(authority.enrollment_trust))
    return authority


def new_key():
    return ec.generate_private_key(ec.SECP256R1())


def expiring(authority, days, key=None):
    """An operating certificate with `days` left (real CA, made by hand for the short life)."""
    key = key or new_key()
    return device_certs.hand_made(
        authority.operating, SERIAL, days=days + 1, start_days=-1, key=key
    )


@pytest.fixture
def board(db, authority):
    birth, _ = authority.issue(SERIAL, "birth")
    register(db, SERIAL, birth, CertificatePurpose.BIRTH)
    return birth


@pytest.fixture
def old(db, authority, board):
    """A board whose operating certificate has 30 days left (inside the renewal window)."""
    cert = expiring(authority, 30)
    register(db, SERIAL, cert, CertificatePurpose.OPERATING)
    return cert


@pytest.fixture
def factory(make_user):
    return auth_headers_for(make_user(role=UserRole.FACTORY))


def hdr(cert, name=OP):
    return {name: device_certs.header_value(cert)}


def enroll(client, birth, key=None):
    csr = device_certs.csr_pem(SERIAL, key or new_key())
    return client.post("/api/device/enroll", json={"csr_pem": csr}, headers=hdr(birth, BIRTH))


def renew(client, cert, key=None, csr=None):
    csr = csr or device_certs.csr_pem(SERIAL, key or new_key())
    return client.post("/api/device/renew", json={"csr_pem": csr}, headers=hdr(cert))


def sign(authority, request_json, **kw):
    """What the factory's signing tool does: sign the CSR of a waiting request."""
    csr = x509.load_pem_x509_csr(request_json["csr_pem"].encode())
    key = csr.public_key()
    now = datetime.now(UTC)
    days = kw.get("days", 365)
    builder = (
        x509.CertificateBuilder()
        .subject_name(csr.subject)
        .issuer_name(authority.operating.ca.subject)
        .public_key(key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False
        )
    )
    return builder.sign(authority.operating.key, hashes.SHA256())


def waiting(client, factory):
    return client.get("/api/factory/enrollments", headers=factory).json()


def hand_back(client, factory, request_id, cert):
    return client.post(
        f"/api/factory/enrollments/{request_id}/issue",
        json={"certificate_pem": cert.public_bytes(PEM).decode()},
        headers=factory,
    )


# ── asking to renew ──────────────────────────────────────────────────────────
def test_a_board_in_its_last_60_days_can_ask_for_a_renewal(client, old, db, factory):
    r = renew(client, old)
    assert r.status_code == 200, r.text
    (item,) = waiting(client, factory)
    assert item["kind"] == "renewal" and item["serial"] == SERIAL
    assert item["device_status"] == "active"
    assert db.query(AuditEvent).filter_by(action="device.renewal_requested").count() == 1


def test_too_early_is_refused(client, db, authority, board, factory):
    fresh = expiring(authority, 200)
    register(db, SERIAL, fresh, CertificatePurpose.OPERATING)
    r = renew(client, fresh)
    assert r.status_code == 409 and "Too early" in r.json()["detail"]
    assert db.query(EnrollmentRequest).count() == 0


def test_the_60_day_edge(client, db, authority, board):
    inside = expiring(authority, 59)
    register(db, SERIAL, inside, CertificatePurpose.OPERATING)
    assert renew(client, inside).status_code == 200


def test_renewal_needs_a_new_key(client, db, authority, old, factory):
    """Renewing with the key that is already in use would make the renewal pointless."""
    key = new_key()
    cert = expiring(authority, 20, key=key)
    row = db.query(DeviceCertificate).filter_by(purpose="operating").one()
    row.fingerprint_sha256 = device_certs.fingerprint(cert)
    row.public_key_sha256 = _spki_hash(cert)
    db.commit()
    r = renew(client, cert, key=key)
    assert r.status_code == 422 and "new key" in r.json()["detail"].lower()


def _spki_hash(cert):
    der = cert.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    h = hashes.Hash(hashes.SHA256())
    h.update(der)
    return h.finalize().hex()


def test_the_same_renewal_request_twice_is_one_request(client, old, db):
    csr = device_certs.csr_pem(SERIAL, new_key())
    a = renew(client, old, csr=csr).json()
    b = renew(client, old, csr=csr).json()
    assert a["request_id"] == b["request_id"] and db.query(EnrollmentRequest).count() == 1


def test_a_birth_certificate_cannot_renew(client, board, old):
    r = client.post(
        "/api/device/renew",
        json={"csr_pem": device_certs.csr_pem(SERIAL, new_key())},
        headers=hdr(board),
    )
    assert r.status_code == 401


def test_renewal_is_refused_for_a_blocked_board(client, old, db):
    db.query(Device).filter_by(serial=SERIAL).one().status = "stolen"
    db.commit()
    board_gate.gate.invalidate(SERIAL)
    assert renew(client, old).status_code in (401, 403)


def test_a_board_cannot_ask_in_another_boards_name(client, old):
    other = device_certs.csr_pem("STG-000999", new_key())
    assert renew(client, old, csr=other).status_code == 422


def test_renewal_shares_the_daily_limit(client, old):
    codes = [renew(client, old).status_code for _ in range(12)]
    assert codes.count(200) == 10 and 429 in codes


# ── handing the signed certificate back ──────────────────────────────────────
def test_full_renewal_round_trip(client, old, authority, db, factory):
    key = new_key()
    request_id = renew(client, old, key=key).json()["request_id"]
    (item,) = waiting(client, factory)
    new = sign(authority, item)
    r = hand_back(client, factory, request_id, new)
    assert r.status_code == 200, r.text
    assert waiting(client, factory) == []
    # the board collects it with its OLD certificate (still valid) and gets exactly that certificate
    got = client.get(f"/api/device/renew/{request_id}", headers=hdr(old)).json()
    assert got["status"] == "issued" and got["kind"] == "renewal"
    assert x509.load_pem_x509_certificate(got["certificate_pem"].encode()) == new
    # both certificates are live at once: no gap
    live = db.query(DeviceCertificate).filter_by(purpose="operating", revoked_at=None).all()
    assert len(live) == 2
    assert {c.fingerprint_sha256 for c in live} >= {device_certs.fingerprint(new)}
    assert db.query(AuditEvent).filter_by(action="device.certificate_issued").count() == 1


def test_while_waiting_the_board_sees_pending_and_no_certificate(client, old):
    request_id = renew(client, old).json()["request_id"]
    got = client.get(f"/api/device/renew/{request_id}", headers=hdr(old)).json()
    assert got["status"] == "pending" and got["certificate_pem"] is None


def test_the_new_certificate_works_and_the_old_one_still_works(client, old, authority, factory, db):
    from app.models.vehicle import Vehicle  # noqa: PLC0415

    request_id = renew(client, old).json()["request_id"]
    (item,) = waiting(client, factory)
    new = sign(authority, item)
    hand_back(client, factory, request_id, new)

    def status(cert):
        return client.post(
            "/api/device/clips", json={"client_clip_id": "clip-aaaa-0001"}, headers=hdr(cert)
        ).status_code

    assert status(new) == 409 and status(old) == 409  # both recognised (no vehicle yet)
    _ = Vehicle


def test_handing_back_twice_is_a_harmless_retry(client, old, authority, factory, db):
    request_id = renew(client, old).json()["request_id"]
    (item,) = waiting(client, factory)
    new = sign(authority, item)
    assert hand_back(client, factory, request_id, new).status_code == 200
    assert hand_back(client, factory, request_id, new).status_code == 200
    assert db.query(DeviceCertificate).filter_by(purpose="operating").count() == 2


def test_a_different_certificate_for_an_issued_request_is_refused(client, old, authority, factory):
    request_id = renew(client, old).json()["request_id"]
    (item,) = waiting(client, factory)
    hand_back(client, factory, request_id, sign(authority, item))
    assert hand_back(client, factory, request_id, sign(authority, item)).status_code == 409


def prepared(client, old, factory):
    request_id = renew(client, old).json()["request_id"]
    (item,) = waiting(client, factory)
    return request_id, item


def test_only_the_factory_can_hand_certificates_back(client, old, authority, make_user, factory):
    request_id, item = prepared(client, old, factory)
    cert = sign(authority, item)
    body = {"certificate_pem": cert.public_bytes(PEM).decode()}
    plain = auth_headers_for(make_user())
    url = f"/api/factory/enrollments/{request_id}/issue"
    assert client.post(url, json=body, headers=plain).status_code == 403
    assert client.post(url, json=body).status_code in (401, 403)


def test_a_certificate_for_another_key_is_refused(client, old, authority, factory, db):
    request_id, item = prepared(client, old, factory)
    item = dict(item, csr_pem=device_certs.csr_pem(SERIAL, new_key()))  # signed for a different key
    r = hand_back(client, factory, request_id, sign(authority, item))
    assert r.status_code == 422 and "key" in r.json()["detail"]
    assert db.query(DeviceCertificate).filter_by(purpose="operating").count() == 1


def test_a_certificate_for_another_board_is_refused(client, old, authority, factory):
    """Right key, right CA, wrong name: only the name check can catch this."""
    request_id, item = prepared(client, old, factory)
    csr = x509.load_pem_x509_csr(item["csr_pem"].encode())
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, "STG-000999")]))
        .issuer_name(authority.operating.ca.subject)
        .public_key(csr.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(UTC) - timedelta(minutes=1))
        .not_valid_after(datetime.now(UTC) + timedelta(days=300))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False
        )
        .sign(authority.operating.key, hashes.SHA256())
    )
    r = hand_back(client, factory, request_id, cert)
    assert r.status_code == 422 and "different device" in r.json()["detail"]


def test_a_certificate_from_a_foreign_authority_is_refused(
    client, old, authority, factory, tmp_path
):
    request_id, item = prepared(client, old, factory)
    (tmp_path / "other").mkdir()
    other = device_certs.Authority(tmp_path / "other")
    csr = x509.load_pem_x509_csr(item["csr_pem"].encode())
    cert = (
        x509.CertificateBuilder()
        .subject_name(csr.subject)
        .issuer_name(other.operating.ca.subject)
        .public_key(csr.public_key())
        .serial_number(1)
        .not_valid_before(datetime.now(UTC) - timedelta(days=1))
        .not_valid_after(datetime.now(UTC) + timedelta(days=300))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False
        )
        .sign(other.operating.key, hashes.SHA256())
    )
    assert hand_back(client, factory, request_id, cert).status_code == 422


def test_a_too_long_certificate_is_refused(client, old, authority, factory):
    request_id, item = prepared(client, old, factory)
    r = hand_back(client, factory, request_id, sign(authority, item, days=3000))
    assert r.status_code == 422


def test_an_expired_certificate_is_refused(client, old, authority, factory):
    request_id, item = prepared(client, old, factory)
    csr = x509.load_pem_x509_csr(item["csr_pem"].encode())
    cert = (
        x509.CertificateBuilder()
        .subject_name(csr.subject)
        .issuer_name(authority.operating.ca.subject)
        .public_key(csr.public_key())
        .serial_number(7)
        .not_valid_before(datetime.now(UTC) - timedelta(days=400))
        .not_valid_after(datetime.now(UTC) - timedelta(days=5))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False
        )
        .sign(authority.operating.key, hashes.SHA256())
    )
    assert hand_back(client, factory, request_id, cert).status_code == 422


@pytest.mark.parametrize("junk", ["x" * 120, "-----BEGIN CERTIFICATE-----\n" + "A" * 120])
def test_junk_is_refused_cleanly(client, old, factory, junk):
    request_id, _ = prepared(client, old, factory)
    r = client.post(
        f"/api/factory/enrollments/{request_id}/issue",
        json={"certificate_pem": junk},
        headers=factory,
    )
    assert r.status_code == 422


@pytest.mark.parametrize("status", ["stolen", "retired"])
def test_nothing_is_issued_to_a_blocked_board(client, old, authority, factory, db, status):
    request_id, item = prepared(client, old, factory)
    db.query(Device).filter_by(serial=SERIAL).one().status = status
    db.commit()
    board_gate.gate.invalidate(SERIAL)
    r = hand_back(client, factory, request_id, sign(authority, item))
    assert r.status_code == 409
    assert db.query(DeviceCertificate).filter_by(purpose="operating").count() == 1


def test_never_more_than_two_live_operating_certificates(client, old, authority, factory, db):
    request_id, item = prepared(client, old, factory)
    extra = expiring(authority, 100)
    register(db, SERIAL, extra, CertificatePurpose.OPERATING)  # a second live one appears meanwhile
    r = hand_back(client, factory, request_id, sign(authority, item))
    assert r.status_code == 409 and "two" in r.json()["detail"]


def test_an_unknown_request_is_404(client, factory, authority):
    cert = expiring(authority, 30)
    r = hand_back(client, factory, 99999, cert)
    assert r.status_code == 404


# ── re-enrollment with the birth certificate (operating one expired) ──────────
def test_re_enrollment_after_expiry_round_trip(client, board, authority, factory, db):
    expired = device_certs.hand_made(
        authority.operating, SERIAL, days=10, start_days=-50, key=new_key()
    )
    register(db, SERIAL, expired, CertificatePurpose.OPERATING)
    request_id = enroll(client, board).json()["request_id"]
    (item,) = waiting(client, factory)
    assert item["kind"] == "enrollment"
    new = sign(authority, item)
    assert hand_back(client, factory, request_id, new).status_code == 200
    got = client.get(f"/api/device/enroll/{request_id}", headers=hdr(board, BIRTH)).json()
    assert got["status"] == "issued"
    assert x509.load_pem_x509_certificate(got["certificate_pem"].encode()) == new


def test_an_enrollment_key_cannot_be_reused_after_issue(client, board, authority, factory):
    key = new_key()
    request_id = enroll(client, board, key=key).json()["request_id"]
    (item,) = waiting(client, factory)
    hand_back(client, factory, request_id, sign(authority, item))
    again = enroll(client, board, key=key)
    assert again.status_code == 422


# ── collecting: only your own request, only with the right certificate ────────
def test_a_board_cannot_collect_someone_elses_request(client, old, authority, db, factory):
    request_id, item = prepared(client, old, factory)
    hand_back(client, factory, request_id, sign(authority, item))
    stranger = device_certs.hand_made(authority.operating, "STG-000888", days=30, key=new_key())
    register(db, "STG-000888", stranger, CertificatePurpose.OPERATING)
    r = client.get(f"/api/device/renew/{request_id}", headers=hdr(stranger))
    assert r.status_code == 404


def test_collecting_needs_the_matching_door(client, old, board, authority, factory):
    request_id, item = prepared(client, old, factory)
    hand_back(client, factory, request_id, sign(authority, item))
    # a renewal cannot be read through the enrollment path, nor the reverse
    assert (
        client.get(f"/api/device/enroll/{request_id}", headers=hdr(board, BIRTH)).status_code == 404
    )
    assert client.get(f"/api/device/renew/{request_id}").status_code == 401
    assert (
        client.get(f"/api/device/renew/{request_id}", headers=hdr(board, BIRTH)).status_code == 401
    )


def test_the_factory_list_has_no_secrets(client, old, factory):
    renew(client, old)
    text = client.get("/api/factory/enrollments", headers=factory).text
    assert "PRIVATE" not in text


def test_a_second_renewal_is_refused_once_a_newer_certificate_exists(
    client, old, authority, factory
):
    request_id, item = prepared(client, old, factory)
    hand_back(client, factory, request_id, sign(authority, item))
    r = renew(client, old)
    assert r.status_code == 409 and "newer" in r.json()["detail"]

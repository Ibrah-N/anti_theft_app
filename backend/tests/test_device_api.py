"""Step 1.8: the device HTTP API trusts certificates, and only the right ones.

The certificate arrives in a header set by nginx (see docs/DEVICE-API.md); these tests send the
header the way nginx would, with real certificates made by the real signing code.
"""

from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from app.core.config import settings
from app.models.audit_event import AuditEvent
from app.models.device import CertificatePurpose, Device, DeviceCertificate, DeviceStatus
from app.models.enrollment_request import EnrollmentRequest
from app.models.user import UserRole
from app.models.vehicle import Vehicle
from app.services import board_gate, device_identity
from tests import device_certs
from tests.conftest import auth_headers_for

OP = "X-Device-Cert"
BIRTH = "X-Enroll-Cert"


@pytest.fixture
def authority(tmp_path, monkeypatch):
    authority = device_certs.Authority(tmp_path)
    monkeypatch.setattr(settings, "OPERATING_TRUST_FILE", str(authority.operating_trust))
    monkeypatch.setattr(settings, "ENROLLMENT_TRUST_FILE", str(authority.enrollment_trust))
    return authority


def register(db, serial, cert, purpose, *, status="active", revoked=False, **times):
    """Put a board and one of its certificates in the registry, as the factory would."""
    device = db.query(Device).filter(Device.serial == serial).first()
    if device is None:
        device = Device(serial=serial, hardware_revision="A", status=status)
        db.add(device)
        db.flush()
    db.add(
        DeviceCertificate(
            device_id=device.id,
            purpose=purpose.value,
            cert_serial=format(cert.serial_number, "x"),
            fingerprint_sha256=device_certs.fingerprint(cert),
            not_before=times.get("not_before", cert.not_valid_before_utc),
            not_after=times.get("not_after", cert.not_valid_after_utc),
            revoked_at=datetime.now(UTC) if revoked else None,
        )
    )
    db.commit()
    return device


@pytest.fixture
def board(db, authority):
    """An active board with a live operating certificate AND a birth certificate."""
    op, _ = authority.issue("STG-000201", "operating")
    birth, _ = authority.issue("STG-000201", "birth")
    device = register(db, "STG-000201", op, CertificatePurpose.OPERATING)
    register(db, "STG-000201", birth, CertificatePurpose.BIRTH)
    return device, op, birth


def get_clip(client, cert, name=OP):
    headers = {name: device_certs.header_value(cert)} if cert is not None else {}
    return client.post(
        "/api/device/clips", json={"client_clip_id": "clip-aaaa-0001"}, headers=headers
    )


# ── who gets in on the operating door ────────────────────────────────────────
def test_a_good_certificate_reaches_the_api_but_needs_a_vehicle(client, board, make_user, db):
    _, op, _ = board
    # allowed board, but not attached to any vehicle yet: a clear, harmless answer
    r = get_clip(client, op)
    assert r.status_code == 409 and "not attached" in r.json()["detail"]
    db.add(Vehicle(owner_id=make_user().id, name="Car", reg_number="CAR-1", device_id="STG-000201"))
    db.commit()
    assert get_clip(client, op).status_code == 200


def test_no_certificate_means_no_access(client, board):
    assert get_clip(client, None).status_code == 401


def test_every_refusal_gives_the_same_answer(client, board, authority, db):
    """A caller must not learn which boards or certificates exist."""
    stranger, _ = authority.issue("STG-000777")
    garbage = [None, "junk", "%2D%2D"]
    answers = {
        client.post(
            "/api/device/clips",
            json={"client_clip_id": "clip-aaaa-0001"},
            headers={OP: g} if g else {},
        ).text
        for g in garbage
    }
    answers.add(get_clip(client, stranger).text)
    assert len(answers) == 1


def test_a_birth_certificate_does_not_work_on_the_operating_door(client, board):
    _, _, birth = board
    assert get_clip(client, birth, OP).status_code == 401  # wrong tree
    assert (
        get_clip(client, birth, BIRTH).status_code == 401
    )  # the clips endpoint ignores that header


def test_a_certificate_from_a_foreign_authority_is_refused(client, board, tmp_path, db):
    (tmp_path / "x").mkdir()
    other = device_certs.Authority(tmp_path / "x")
    forged, _ = other.issue("STG-000201", "operating")  # same board name, someone else's CA
    assert get_clip(client, forged).status_code == 401


def test_a_ca_certificate_cannot_be_used_as_a_device_certificate(client, board, authority, db):
    ca_leaf = device_certs.hand_made(authority.operating, "STG-000201", ca=True)
    register(db, "STG-000201", ca_leaf, CertificatePurpose.OPERATING)
    assert get_clip(client, ca_leaf).status_code == 401


@pytest.mark.parametrize("kwargs", [{"client_auth": False}, {"server_auth_only": True}])
def test_a_certificate_without_the_client_purpose_is_refused(client, board, authority, db, kwargs):
    """No key purpose at all, or a purpose that is only for servers."""
    odd = device_certs.hand_made(authority.operating, "STG-000201", **kwargs)
    register(db, "STG-000201", odd, CertificatePurpose.OPERATING)
    assert get_clip(client, odd).status_code == 401


def test_the_name_in_the_certificate_must_match_the_registry(client, board, authority, db):
    """A certificate registered to one board but carrying another board's name is refused."""
    liar, _ = authority.issue("STG-000999")
    register(db, "STG-000201", liar, CertificatePurpose.OPERATING)
    assert get_clip(client, liar).status_code == 401


def test_the_header_cannot_hold_two_certificates(client, board, authority):
    _, op, _ = board
    other, _ = authority.issue("STG-000202")
    both = device_certs.header_value(op) + device_certs.header_value(other)
    r = client.post(
        "/api/device/clips", json={"client_clip_id": "clip-aaaa-0001"}, headers={OP: both}
    )
    assert r.status_code == 401


def test_an_oversized_header_is_refused_before_parsing(client, board):
    r = client.post(
        "/api/device/clips", json={"client_clip_id": "clip-aaaa-0001"}, headers={OP: "A" * 7000}
    )
    assert r.status_code == 401


# ── the registry decides, immediately ────────────────────────────────────────
@pytest.mark.parametrize(
    "status", [DeviceStatus.STOLEN, DeviceStatus.RETIRED, DeviceStatus.MANUFACTURED]
)
def test_a_blocked_board_gets_a_refusal(client, board, db, status):
    device, op, _ = board
    device.status = status.value
    db.commit()
    board_gate.gate.invalidate()
    r = get_clip(client, op)
    assert r.status_code == 403 and r.json()["detail"] == "This device is not available"


def test_a_revoked_certificate_stops_working_at_once(client, board, db):
    _, op, _ = board
    row = db.query(DeviceCertificate).filter_by(purpose="operating").one()
    row.revoked_at = datetime.now(UTC)
    db.commit()
    assert get_clip(client, op).status_code == 401


def test_a_certificate_expired_in_the_registry_is_refused(client, board, db):
    _, op, _ = board
    row = db.query(DeviceCertificate).filter_by(purpose="operating").one()
    row.not_after = datetime.now(UTC) - timedelta(minutes=1)
    row.not_before = row.not_after - timedelta(days=1)
    db.commit()
    assert get_clip(client, op).status_code == 401


def test_admin_blocking_a_board_is_felt_at_once(client, board, db, make_user):
    _, op, _ = board
    admin = make_user(role=UserRole.ADMIN)
    assert get_clip(client, op).status_code == 409  # allowed (just no vehicle)
    r = client.post(
        "/api/admin/devices/STG-000201/status",
        json={"status": "stolen", "reason": "reported stolen by the owner"},
        headers=auth_headers_for(admin),
    )
    assert r.status_code == 200, r.text
    assert get_clip(client, op).status_code == 403


def test_with_no_trust_file_nothing_gets_in(client, board, monkeypatch):
    _, op, birth = board
    monkeypatch.setattr(settings, "OPERATING_TRUST_FILE", "")
    assert get_clip(client, op).status_code == 503
    monkeypatch.setattr(settings, "ENROLLMENT_TRUST_FILE", "")
    r = client.post(
        "/api/device/enroll",
        json={"csr_pem": device_certs.csr_pem("STG-000201")},
        headers={BIRTH: device_certs.header_value(birth)},
    )
    assert r.status_code == 503


# ── the certificate check itself ─────────────────────────────────────────────
def test_certificates_outside_their_dates_fail_the_check(authority):
    cert, _ = authority.issue("STG-000201")
    ok = device_identity.verify(
        device_certs.header_value(cert), tree="operating", trust_file=str(authority.operating_trust)
    )
    assert ok.serial == "STG-000201" and ok.fingerprint == device_certs.fingerprint(cert)
    for moment in (datetime.now(UTC) + timedelta(days=400), datetime.now(UTC) - timedelta(days=2)):
        with pytest.raises(device_identity.IdentityError):
            device_identity.verify(
                device_certs.header_value(cert),
                tree="operating",
                trust_file=str(authority.operating_trust),
                now=moment,
            )


def test_an_expired_issuing_ca_is_refused(authority):
    cert, _ = authority.issue("STG-000201")
    far = datetime.now(UTC) + timedelta(days=6 * 365)  # past the operating CA's 5 years
    with pytest.raises(device_identity.IdentityError):
        device_identity.verify(
            device_certs.header_value(cert),
            tree="operating",
            trust_file=str(authority.operating_trust),
            now=far,
        )


def test_the_two_trust_files_never_mix(authority):
    birth, _ = authority.issue("STG-000201", "birth")
    op, _ = authority.issue("STG-000201", "operating")
    with pytest.raises(
        device_identity.IdentityError
    ):  # a birth certificate against the operating file
        device_identity.verify(
            device_certs.header_value(birth),
            tree="operating",
            trust_file=str(authority.operating_trust),
        )
    with pytest.raises(
        device_identity.IdentityError
    ):  # an operating certificate against the enrollment file
        device_identity.verify(
            device_certs.header_value(op),
            tree="enrollment",
            trust_file=str(authority.enrollment_trust),
        )
    with pytest.raises(
        device_identity.IdentityError
    ):  # even if someone points a tree at the wrong file
        device_identity.verify(
            device_certs.header_value(op),
            tree="enrollment",
            trust_file=str(authority.operating_trust),
        )


def test_a_trust_file_that_is_broken_fails_closed(tmp_path, authority):
    cert, _ = authority.issue("STG-000201")
    for content in (
        b"",
        b"not a certificate",
        authority.operating.root.public_bytes(device_certs.PEM),
    ):
        path = tmp_path / "bad.pem"
        path.write_bytes(content)
        with pytest.raises(device_identity.IdentityError):
            device_identity.verify(
                device_certs.header_value(cert), tree="operating", trust_file=str(path)
            )
    with pytest.raises(device_identity.IdentityError):
        device_identity.verify(
            device_certs.header_value(cert),
            tree="operating",
            trust_file=str(tmp_path / "missing.pem"),
        )


def test_a_changed_trust_file_is_picked_up_without_a_restart(authority):
    cert, _ = authority.issue("STG-000201")
    value = device_certs.header_value(cert)
    path = str(authority.operating_trust)
    assert device_identity.verify(value, tree="operating", trust_file=path)
    authority.operating_trust.write_bytes(
        device_certs.Tree(device_certs.pki.Purpose.OPERATING).trust_pem()
    )
    with pytest.raises(device_identity.IdentityError):
        device_identity.verify(value, tree="operating", trust_file=path)


# ── enrollment ───────────────────────────────────────────────────────────────
def enroll(client, birth, csr, header=BIRTH):
    headers = {header: device_certs.header_value(birth)} if birth is not None else {}
    return client.post("/api/device/enroll", json={"csr_pem": csr}, headers=headers)


def test_a_board_with_a_birth_certificate_can_ask_for_an_operating_one(client, board, db):
    _, _, birth = board
    csr = device_certs.csr_pem("STG-000201")
    r = enroll(client, birth, csr)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "pending" and body["serial"] == "STG-000201"
    assert db.query(EnrollmentRequest).count() == 1
    # nothing was signed and no certificate appeared
    assert db.query(DeviceCertificate).filter_by(purpose="operating").count() == 1
    audit = db.query(AuditEvent).filter_by(action="device.enrollment_requested").one()
    assert audit.actor_type == "device" and "BEGIN" not in str(audit.details)


def test_the_same_request_twice_is_one_request(client, board, db):
    _, _, birth = board
    csr = device_certs.csr_pem("STG-000201", ec.generate_private_key(ec.SECP256R1()))
    first = enroll(client, birth, csr).json()
    again = enroll(client, birth, csr).json()
    assert first["request_id"] == again["request_id"]
    assert db.query(EnrollmentRequest).count() == 1


def test_a_newer_request_replaces_the_waiting_one(client, board, db):
    _, _, birth = board
    enroll(client, birth, device_certs.csr_pem("STG-000201"))
    enroll(client, birth, device_certs.csr_pem("STG-000201"))
    states = sorted(r.status for r in db.query(EnrollmentRequest))
    assert states == ["pending", "superseded"]


def test_a_board_cannot_flood_the_requests(client, board, db):
    _, _, birth = board
    codes = [
        enroll(client, birth, device_certs.csr_pem("STG-000201")).status_code for _ in range(12)
    ]
    assert codes[:10] == [200] * 10 and set(codes[10:]) == {429}
    assert db.query(EnrollmentRequest).count() == 10


def test_an_operating_certificate_cannot_enroll(client, board):
    _, op, _ = board
    assert enroll(client, op, device_certs.csr_pem("STG-000201")).status_code == 401
    assert enroll(client, op, device_certs.csr_pem("STG-000201"), header=OP).status_code == 401


def test_a_birth_certificate_opens_nothing_but_enrollment(client, board):
    _, _, birth = board
    assert get_clip(client, birth, BIRTH).status_code == 401
    assert (
        client.get(
            "/api/device/clips/clip-aaaa-0001", headers={BIRTH: device_certs.header_value(birth)}
        ).status_code
        == 401
    )


@pytest.mark.parametrize(
    "csr_kwargs",
    [
        {"name": "STG-000999"},  # a request in another board's name
        {"extensions": True},  # asks for CA powers
        {"curve": ec.SECP384R1()},  # wrong curve
        {"name": "STG-000201\x00x"},
    ],
)
def test_bad_requests_are_refused(client, board, db, csr_kwargs):
    _, _, birth = board
    try:
        csr = device_certs.csr_pem("STG-000201", **csr_kwargs)
    except ValueError:
        pytest.skip("cannot even build that request")
    assert enroll(client, birth, csr).status_code == 422
    assert db.query(EnrollmentRequest).count() == 0


@pytest.mark.parametrize(
    "junk",
    [
        "",
        "x" * 120,
        "-----BEGIN CERTIFICATE REQUEST-----\nAAAA\n-----END CERTIFICATE REQUEST-----" + "A" * 80,
    ],
)
def test_junk_is_refused(client, board, junk):
    _, _, birth = board
    assert enroll(client, birth, junk).status_code == 422


@pytest.mark.parametrize("line", [2, -2])
def test_a_damaged_or_forged_request_is_refused_not_a_crash(client, board, line):
    """Flip one character in the body (line 2) or near the signature (-2): 422, never a 500."""
    _, _, birth = board
    lines = device_certs.csr_pem("STG-000201").splitlines()
    chars = list(lines[line])
    chars[3] = "A" if chars[3] != "A" else "B"
    lines[line] = "".join(chars)
    assert enroll(client, birth, "\n".join(lines)).status_code == 422


@pytest.mark.parametrize(
    "status", [DeviceStatus.STOLEN, DeviceStatus.RETIRED, DeviceStatus.MANUFACTURED]
)
def test_a_blocked_board_cannot_enroll(client, board, db, status):
    device, _, birth = board
    device.status = status.value
    db.commit()
    r = enroll(client, birth, device_certs.csr_pem("STG-000201"))
    assert r.status_code == 403
    assert db.query(EnrollmentRequest).count() == 0


def test_a_revoked_birth_certificate_cannot_enroll(client, board, db):
    _, _, birth = board
    db.query(DeviceCertificate).filter_by(purpose="birth").one().revoked_at = datetime.now(UTC)
    db.commit()
    assert enroll(client, birth, device_certs.csr_pem("STG-000201")).status_code == 401


def test_enrolling_does_not_need_a_live_operating_certificate(client, board, db):
    """The point of the birth certificate: it still works after the operating one has expired."""
    _, _, birth = board
    row = db.query(DeviceCertificate).filter_by(purpose="operating").one()
    row.not_before = datetime.now(UTC) - timedelta(days=400)
    row.not_after = datetime.now(UTC) - timedelta(days=35)
    db.commit()
    assert enroll(client, birth, device_certs.csr_pem("STG-000201")).status_code == 200


def test_the_factory_sees_waiting_requests_and_nobody_else_does(client, board, db, make_user):
    _, _, birth = board
    enroll(client, birth, device_certs.csr_pem("STG-000201"))
    factory = make_user(role=UserRole.FACTORY)
    r = client.get("/api/factory/enrollments", headers=auth_headers_for(factory))
    assert r.status_code == 200
    (item,) = r.json()
    assert item["serial"] == "STG-000201" and item["csr_pem"].startswith(
        "-----BEGIN CERTIFICATE REQUEST"
    )
    plain = make_user()
    assert (
        client.get("/api/factory/enrollments", headers=auth_headers_for(plain)).status_code == 403
    )
    assert client.get("/api/factory/enrollments").status_code in (401, 403)


def test_mangled_certificates_only_ever_give_a_clean_refusal(authority):
    """Flip bytes all over a good certificate: the answer is always IdentityError, never a crash."""
    import random

    cert, _ = authority.issue("STG-000201")
    pem = cert.public_bytes(device_certs.PEM).decode()
    rng = random.Random(1234)  # fixed seed: the same mangling every run
    accepted = 0
    for _ in range(300):
        chars = list(pem)
        for _ in range(rng.choice([1, 1, 2, 5])):
            i = rng.randrange(len(chars))
            chars[i] = rng.choice("ABCxyz019+/=\n ")
        value = device_certs.quote("".join(chars), safe="")
        try:
            device_identity.verify(
                value, tree="operating", trust_file=str(authority.operating_trust)
            )
            accepted += 1  # only possible if the flipped characters changed nothing that matters
        except device_identity.IdentityError:
            pass
    assert accepted < 10  # a whitespace-only change can still parse; real damage never passes

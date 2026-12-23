"""Step 1.3: the factory API: registering devices, recording certificates, releasing or retiring."""

from datetime import UTC, datetime, timedelta

import pytest

from app.core.config import settings
from app.models.audit_event import AuditEvent
from app.models.device import Device, DeviceCertificate, DeviceStatus
from app.models.user import UserRole
from tests.conftest import auth_headers_for

SERIAL = "STG-000001"
FP_BIRTH = "b1" * 32
FP_OPERATING = "a1" * 32


@pytest.fixture
def factory(make_user):
    return make_user(role=UserRole.FACTORY.value)


@pytest.fixture
def headers(factory):
    return auth_headers_for(factory)


def _iso(moment: datetime) -> str:
    return moment.isoformat()


def _cert_body(purpose="operating", fingerprint=FP_OPERATING, days=365, start=None, **overrides):
    start = start or datetime.now(UTC) - timedelta(minutes=5)
    body = {
        "purpose": purpose,
        "cert_serial": "0a1b",
        "fingerprint_sha256": fingerprint,
        "not_before": _iso(start),
        "not_after": _iso(start + timedelta(days=days)),
    }
    body.update(overrides)
    return body


def _create(client, headers, serial=SERIAL, revision="A"):
    return client.post(
        "/api/factory/devices",
        json={"serial": serial, "hardware_revision": revision},
        headers=headers,
    )


def _certify(client, headers, serial=SERIAL):
    """Give a device both certificates, the way the provisioning PC will."""
    birth = client.post(
        f"/api/factory/devices/{serial}/certificates",
        json=_cert_body("birth", FP_BIRTH, days=5 * 365),
        headers=headers,
    )
    operating = client.post(
        f"/api/factory/devices/{serial}/certificates", json=_cert_body(), headers=headers
    )
    assert birth.status_code == 201 and operating.status_code == 201


def _audit(db, action):
    return db.query(AuditEvent).filter(AuditEvent.action == action).order_by(AuditEvent.id).all()


# ── register a device ────────────────────────────────────────────────────────
def test_register_a_device(client, db, headers, factory):
    response = _create(client, headers)
    assert response.status_code == 201
    body = response.json()
    assert body["serial"] == SERIAL
    assert body["status"] == "manufactured"
    assert body["hardware_revision"] == "A"
    assert body["certificates"] == []

    event = _audit(db, "device.created")[0]
    assert event.actor_id == str(factory.id)
    assert event.target_id == SERIAL
    assert event.details == {"hardware_revision": "A"}


def test_repeating_the_same_registration_is_safe(client, db, headers):
    assert _create(client, headers).status_code == 201
    again = _create(client, headers)
    assert again.status_code == 200
    assert db.query(Device).filter(Device.serial == SERIAL).count() == 1
    assert len(_audit(db, "device.created")) == 1


def test_same_serial_with_another_revision_is_a_conflict(client, headers):
    _create(client, headers, revision="A")
    response = _create(client, headers, revision="B")
    assert response.status_code == 409


@pytest.mark.parametrize(
    ("environment", "serial", "accepted"),
    [
        ("production", "AGS-000123", True),
        ("production", "STG-000123", False),
        ("staging", "STG-000123", True),
        ("staging", "AGS-000123", False),
        ("development", "AGS-000123", True),
        ("development", "STG-000123", True),
        ("production", "esp-001", False),
        ("production", "AGS-12345", False),
        ("production", "AGS-1234567", False),
        ("production", "ags-000123", False),
        ("production", "AGS-000123 ", False),
    ],
)
def test_serial_format_depends_on_the_environment(
    client, headers, monkeypatch, environment, serial, accepted
):
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    response = _create(client, headers, serial=serial)
    assert response.status_code == (201 if accepted else 422)


def test_look_up_a_device(client, headers):
    _create(client, headers)
    _certify(client, headers)
    body = client.get(f"/api/factory/devices/{SERIAL}", headers=headers).json()
    assert {c["purpose"] for c in body["certificates"]} == {"birth", "operating"}
    assert all(len(c["fingerprint_sha256"]) == 64 for c in body["certificates"])


def test_look_up_an_unknown_device(client, headers):
    assert client.get("/api/factory/devices/STG-999999", headers=headers).status_code == 404


# ── record a certificate ─────────────────────────────────────────────────────
def test_record_a_certificate(client, db, headers, factory):
    _create(client, headers)
    response = client.post(
        f"/api/factory/devices/{SERIAL}/certificates", json=_cert_body(), headers=headers
    )
    assert response.status_code == 201
    assert response.json()["certificates"][0]["purpose"] == "operating"

    event = _audit(db, "device.certificate_registered")[0]
    assert event.actor_id == str(factory.id)
    assert event.details == {
        "purpose": "operating",
        "cert_serial": "0a1b",
        "fingerprint": FP_OPERATING,
    }


def test_repeating_a_certificate_registration_is_safe(client, db, headers):
    _create(client, headers)
    body = _cert_body()
    assert (
        client.post(
            f"/api/factory/devices/{SERIAL}/certificates", json=body, headers=headers
        ).status_code
        == 201
    )
    again = client.post(f"/api/factory/devices/{SERIAL}/certificates", json=body, headers=headers)
    assert again.status_code == 200
    assert db.query(DeviceCertificate).count() == 1
    assert len(_audit(db, "device.certificate_registered")) == 1


def test_a_fingerprint_cannot_belong_to_two_devices(client, headers):
    _create(client, headers, serial="STG-000001")
    _create(client, headers, serial="STG-000002")
    body = _cert_body()
    client.post("/api/factory/devices/STG-000001/certificates", json=body, headers=headers)
    response = client.post(
        "/api/factory/devices/STG-000002/certificates", json=body, headers=headers
    )
    assert response.status_code == 409


def test_certificate_for_an_unknown_device(client, headers):
    response = client.post(
        "/api/factory/devices/STG-424242/certificates", json=_cert_body(), headers=headers
    )
    assert response.status_code == 404


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"days": 400 + 1}, "at most"),  # operating: longer than allowed
        ({"days": -1}, "later than"),  # ends before it starts
        ({"days": 0}, "later than"),
        ({"start": datetime.now(UTC) - timedelta(days=500), "days": 365}, "expired"),
        ({"start": datetime.now(UTC) + timedelta(days=30)}, "too far in the future"),
    ],
)
def test_unreasonable_certificate_dates_are_refused(client, headers, overrides, message):
    _create(client, headers)
    response = client.post(
        f"/api/factory/devices/{SERIAL}/certificates", json=_cert_body(**overrides), headers=headers
    )
    assert response.status_code == 422
    assert message in response.json()["detail"]


def test_a_birth_certificate_may_be_longer_than_an_operating_one(client, headers):
    _create(client, headers)
    ok = client.post(
        f"/api/factory/devices/{SERIAL}/certificates",
        json=_cert_body("birth", FP_BIRTH, days=5 * 365),
        headers=headers,
    )
    too_long = client.post(
        f"/api/factory/devices/{SERIAL}/certificates",
        json=_cert_body("birth", "c3" * 32, days=7 * 365),
        headers=headers,
    )
    assert ok.status_code == 201
    assert too_long.status_code == 422


@pytest.mark.parametrize(
    "bad",
    [
        {"fingerprint_sha256": "AB" * 32},  # upper-case
        {"fingerprint_sha256": "ab" * 31},  # too short
        {"fingerprint_sha256": "zz" * 32},  # not hex
        {"purpose": "root"},
        {"not_before": "2026-01-01T00:00:00"},  # no time zone
        {"cert_serial": ""},
    ],
)
def test_malformed_certificate_requests_are_refused(client, headers, bad):
    _create(client, headers)
    response = client.post(
        f"/api/factory/devices/{SERIAL}/certificates", json=_cert_body(**bad), headers=headers
    )
    assert response.status_code == 422


def test_only_one_live_certificate_per_purpose(client, headers):
    _create(client, headers)
    first = client.post(
        f"/api/factory/devices/{SERIAL}/certificates", json=_cert_body(), headers=headers
    )
    second = client.post(
        f"/api/factory/devices/{SERIAL}/certificates",
        json=_cert_body(fingerprint="d4" * 32),
        headers=headers,
    )
    assert first.status_code == 201
    assert second.status_code == 409


def test_a_replacement_is_allowed_once_the_old_certificate_is_revoked(client, db, headers):
    _create(client, headers)
    client.post(f"/api/factory/devices/{SERIAL}/certificates", json=_cert_body(), headers=headers)
    old = db.query(DeviceCertificate).one()
    old.revoked_at = datetime.now(UTC)
    db.commit()
    again = client.post(
        f"/api/factory/devices/{SERIAL}/certificates",
        json=_cert_body(fingerprint="d4" * 32),
        headers=headers,
    )
    assert again.status_code == 201


@pytest.mark.parametrize("status", [DeviceStatus.ACTIVE, DeviceStatus.STOLEN, DeviceStatus.RETIRED])
def test_certificates_cannot_be_added_to_customer_or_finished_devices(client, db, headers, status):
    _create(client, headers)
    device = db.query(Device).filter(Device.serial == SERIAL).one()
    device.status = status.value
    db.commit()
    response = client.post(
        f"/api/factory/devices/{SERIAL}/certificates", json=_cert_body(), headers=headers
    )
    assert response.status_code == 409


# ── release a board ──────────────────────────────────────────────────────────
def test_release_needs_both_certificates(client, headers):
    _create(client, headers)
    url = f"/api/factory/devices/{SERIAL}/status"

    none = client.post(url, json={"status": "unclaimed"}, headers=headers)
    assert none.status_code == 409
    assert "birth" in none.json()["detail"] and "operating" in none.json()["detail"]

    client.post(
        f"/api/factory/devices/{SERIAL}/certificates",
        json=_cert_body("birth", FP_BIRTH, days=5 * 365),
        headers=headers,
    )
    only_birth = client.post(url, json={"status": "unclaimed"}, headers=headers)
    assert only_birth.status_code == 409
    assert "operating" in only_birth.json()["detail"] and "birth" not in only_birth.json()["detail"]


def test_release_a_finished_board(client, db, headers, factory):
    _create(client, headers)
    _certify(client, headers)
    response = client.post(
        f"/api/factory/devices/{SERIAL}/status", json={"status": "unclaimed"}, headers=headers
    )
    assert response.status_code == 200
    assert response.json()["status"] == "unclaimed"

    event = _audit(db, "device.status_changed")[0]
    assert event.actor_id == str(factory.id)
    assert event.details == {"from": "manufactured", "to": "unclaimed"}


def test_repeating_a_release_is_safe(client, db, headers):
    _create(client, headers)
    _certify(client, headers)
    url = f"/api/factory/devices/{SERIAL}/status"
    client.post(url, json={"status": "unclaimed"}, headers=headers)
    again = client.post(url, json={"status": "unclaimed"}, headers=headers)
    assert again.status_code == 200
    assert len(_audit(db, "device.status_changed")) == 1


def test_a_certificate_that_expired_does_not_count_for_release(client, db, headers):
    _create(client, headers)
    _certify(client, headers)
    for cert in db.query(DeviceCertificate).filter(DeviceCertificate.purpose == "operating"):
        cert.not_before = datetime.now(UTC) - timedelta(days=400)
        cert.not_after = datetime.now(UTC) - timedelta(days=1)
    db.commit()
    response = client.post(
        f"/api/factory/devices/{SERIAL}/status", json={"status": "unclaimed"}, headers=headers
    )
    assert response.status_code == 409
    assert "operating" in response.json()["detail"]


# ── retire a failed board ────────────────────────────────────────────────────
def test_retire_a_failed_board_revokes_its_certificates(client, db, headers):
    _create(client, headers)
    _certify(client, headers)
    response = client.post(
        f"/api/factory/devices/{SERIAL}/status",
        json={"status": "retired", "reason": "camera failed the test"},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["status"] == "retired"
    for cert in response.json()["certificates"]:
        assert cert["revoked_at"] is not None
        assert cert["revoke_reason"] == "factory: camera failed the test"

    event = _audit(db, "device.status_changed")[0]
    assert event.details == {
        "from": "manufactured",
        "to": "retired",
        "reason": "camera failed the test",
        "certificates_revoked": 2,
    }


def test_a_reason_is_required_to_retire(client, headers):
    _create(client, headers)
    for body in (
        {"status": "retired"},
        {"status": "retired", "reason": "  "},
        {"status": "retired", "reason": "x"},
    ):
        response = client.post(f"/api/factory/devices/{SERIAL}/status", json=body, headers=headers)
        assert response.status_code == 422


def test_a_released_board_can_still_be_retired(client, headers):
    _create(client, headers)
    _certify(client, headers)
    client.post(
        f"/api/factory/devices/{SERIAL}/status", json={"status": "unclaimed"}, headers=headers
    )
    response = client.post(
        f"/api/factory/devices/{SERIAL}/status",
        json={"status": "retired", "reason": "recalled batch"},
        headers=headers,
    )
    assert response.status_code == 200


@pytest.mark.parametrize("current", [DeviceStatus.ACTIVE, DeviceStatus.STOLEN])
def test_the_factory_cannot_retire_a_customers_device(client, db, headers, current):
    _create(client, headers)
    db.query(Device).filter(Device.serial == SERIAL).one().status = current.value
    db.commit()
    response = client.post(
        f"/api/factory/devices/{SERIAL}/status",
        json={"status": "retired", "reason": "just because"},
        headers=headers,
    )
    assert response.status_code == 409


def test_a_retired_device_stays_retired(client, headers):
    _create(client, headers)
    client.post(
        f"/api/factory/devices/{SERIAL}/status",
        json={"status": "retired", "reason": "failed test"},
        headers=headers,
    )
    response = client.post(
        f"/api/factory/devices/{SERIAL}/status", json={"status": "unclaimed"}, headers=headers
    )
    assert response.status_code == 409


@pytest.mark.parametrize("status", ["active", "stolen", "manufactured", "banana"])
def test_the_factory_can_only_set_unclaimed_or_retired(client, headers, status):
    _create(client, headers)
    response = client.post(
        f"/api/factory/devices/{SERIAL}/status", json={"status": status}, headers=headers
    )
    assert response.status_code == 422


def test_unknown_device_status_change(client, headers):
    response = client.post(
        "/api/factory/devices/STG-424242/status", json={"status": "unclaimed"}, headers=headers
    )
    assert response.status_code == 404


# ── audit entries never hold secrets ─────────────────────────────────────────
def test_factory_audit_entries_hold_no_secret(client, db, headers):
    _create(client, headers)
    _certify(client, headers)
    client.post(
        f"/api/factory/devices/{SERIAL}/status", json={"status": "unclaimed"}, headers=headers
    )
    forbidden = ("password", "token", "secret", "authorization", "bearer", "private")
    for event in db.query(AuditEvent).filter(AuditEvent.action.like("device.%")).all():
        flat = (str(event.details) + str(event.action)).lower()
        assert not any(word in flat for word in forbidden), event.details

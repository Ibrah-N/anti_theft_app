"""Step 1.1: the device registry, its certificates, and the append-only audit log."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.models.audit_event import ActorType, AuditEvent
from app.models.device import Device, DeviceCertificate, DeviceStatus
from app.models.vehicle import Vehicle
from app.services.audit import record_audit
from tests.conftest import auth_headers_for, register_allowed_board

FINGERPRINT = "ab" * 32  # 64 lower-case hex characters


def _cert(device: Device, **overrides) -> DeviceCertificate:
    now = datetime.now(UTC)
    values = {
        "device_id": device.id,
        "purpose": "operating",
        "cert_serial": "01",
        "fingerprint_sha256": FINGERPRINT,
        "not_before": now,
        "not_after": now + timedelta(days=365),
    }
    values.update(overrides)
    return DeviceCertificate(**values)


@pytest.fixture
def device(db) -> Device:
    d = Device(serial="AGS-000001", hardware_revision="A")
    db.add(d)
    db.flush()
    return d


# ── devices ──────────────────────────────────────────────────────────────────
def test_new_device_starts_as_manufactured(db, device):
    db.refresh(device)
    assert device.status == DeviceStatus.MANUFACTURED
    assert device.created_at is not None


def test_serial_must_be_unique(db, device):
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(Device(serial="AGS-000001"))
        db.flush()


def test_unknown_status_is_refused(db):
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(Device(serial="AGS-000002", status="hacked"))
        db.flush()


@pytest.mark.parametrize("status", [s.value for s in DeviceStatus])
def test_every_documented_status_is_accepted(db, status):
    db.add(Device(serial=f"AGS-{status}", status=status))
    db.flush()


# ── certificates ─────────────────────────────────────────────────────────────
def test_device_can_hold_several_certificates(db, device):
    db.add(_cert(device, cert_serial="01", fingerprint_sha256="aa" * 32))
    db.add(_cert(device, cert_serial="02", fingerprint_sha256="bb" * 32))
    db.flush()
    db.refresh(device)
    assert len(device.certificates) == 2


def test_fingerprint_must_be_unique(db, device):
    db.add(_cert(device))
    db.flush()
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(_cert(device, cert_serial="02"))
        db.flush()


@pytest.mark.parametrize("bad", ["", "abc", "AB" * 32, "zz" * 32, "ab" * 33])
def test_fingerprint_must_be_64_lowercase_hex(db, device, bad):
    # Too long is stopped by the column size (DataError), the rest by the CHECK (IntegrityError).
    with pytest.raises(DBAPIError), db.begin_nested():
        db.add(_cert(device, fingerprint_sha256=bad))
        db.flush()


def test_certificate_must_expire_after_it_starts(db, device):
    now = datetime.now(UTC)
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(_cert(device, not_before=now, not_after=now))
        db.flush()


def test_certificate_needs_a_real_device(db):
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(
            DeviceCertificate(
                device_id=999999,
                cert_serial="01",
                fingerprint_sha256=FINGERPRINT,
                not_before=datetime.now(UTC),
                not_after=datetime.now(UTC) + timedelta(days=1),
            )
        )
        db.flush()


def test_device_with_certificates_cannot_be_deleted(db, device):
    db.add(_cert(device))
    db.flush()
    with pytest.raises(IntegrityError), db.begin_nested():
        db.execute(text("DELETE FROM devices WHERE id = :id"), {"id": device.id})


# ── audit log ────────────────────────────────────────────────────────────────
def test_record_audit_writes_one_row(db):
    record_audit(
        db,
        action="test.happened",
        actor_type=ActorType.SYSTEM,
        target_type="device",
        target_id=7,
        details={"count": 3},
    )
    db.flush()
    event = db.query(AuditEvent).filter(AuditEvent.action == "test.happened").one()
    assert event.actor_type == "system"
    assert event.actor_id is None
    assert event.target_id == "7"
    assert event.details == {"count": 3}
    assert event.occurred_at is not None


def test_audit_event_cannot_be_updated(db):
    record_audit(db, action="test.keep", actor_type=ActorType.SYSTEM)
    db.flush()
    with pytest.raises(DBAPIError, match="append-only"), db.begin_nested():
        db.execute(text("UPDATE audit_events SET action = 'rewritten'"))


def test_audit_event_cannot_be_deleted(db):
    record_audit(db, action="test.keep", actor_type=ActorType.SYSTEM)
    db.flush()
    with pytest.raises(DBAPIError, match="append-only"), db.begin_nested():
        db.execute(text("DELETE FROM audit_events"))


def test_audit_log_cannot_be_truncated(db):
    with pytest.raises(DBAPIError, match="append-only"), db.begin_nested():
        db.execute(text("TRUNCATE audit_events"))


def test_audit_actor_type_is_checked(db):
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(AuditEvent(actor_type="robot", action="x"))
        db.flush()


@pytest.mark.parametrize(
    "field", ["password", "access_token", "device_key", "client_secret", "Authorization"]
)
def test_audit_details_refuse_secret_looking_fields(db, field):
    with pytest.raises(ValueError, match="secrets"):
        record_audit(db, action="x", actor_type=ActorType.SYSTEM, details={field: "value"})


# ── attaching a vehicle to a board (step 1.7: only registered, released boards) ──
def _register(client, user, device_id="REG-0001"):
    return client.post(
        "/api/vehicle/register",
        json={"name": "Car", "reg_number": f"PLATE-{device_id}", "device_id": device_id},
        headers=auth_headers_for(user),
    )


def test_register_attaches_a_vehicle_to_a_released_board_and_audits_it(client, db, user):
    register_allowed_board(db, "REG-0001")
    db.flush()
    assert _register(client, user).status_code == 201

    device = db.query(Device).filter(Device.serial == "REG-0001").one()
    assert device.status == DeviceStatus.ACTIVE
    assert device.hardware_revision == "A"  # the registry row is the factory's, untouched

    vehicle = db.query(Vehicle).filter(Vehicle.device_id == "REG-0001").one()
    event = db.query(AuditEvent).filter(AuditEvent.action == "vehicle.registered").one()
    assert event.actor_type == "user"
    assert event.actor_id == str(user.id)
    assert event.target_type == "device"
    assert event.target_id == "REG-0001"
    assert event.details == {"vehicle_id": vehicle.id}


def test_register_leaves_the_boards_status_alone(client, db, user):
    register_allowed_board(db, "REG-0002", status=DeviceStatus.UNCLAIMED.value)
    db.flush()

    assert _register(client, user, "REG-0002").status_code == 201

    devices = db.query(Device).filter(Device.serial == "REG-0002").all()
    assert len(devices) == 1
    assert devices[0].status == DeviceStatus.UNCLAIMED  # claiming is a later step


def test_a_made_up_board_is_refused_and_creates_nothing(client, db, user):
    assert _register(client, user, "MADE-UP-1").status_code == 404

    assert db.query(Device).filter(Device.serial == "MADE-UP-1").count() == 0
    assert db.query(Vehicle).filter(Vehicle.device_id == "MADE-UP-1").count() == 0
    assert db.query(AuditEvent).filter(AuditEvent.action == "vehicle.registered").count() == 0


@pytest.mark.parametrize(
    "status", [DeviceStatus.MANUFACTURED, DeviceStatus.STOLEN, DeviceStatus.RETIRED]
)
def test_a_board_that_may_not_talk_cannot_be_attached(client, db, user, status):
    register_allowed_board(db, "REG-0005", status=status.value)
    db.flush()
    response = _register(client, user, "REG-0005")
    assert response.status_code == 404
    assert response.json() == {"detail": "Unknown device"}  # the same answer as "no such board"
    assert db.query(Vehicle).filter(Vehicle.device_id == "REG-0005").count() == 0


def test_a_board_without_a_live_certificate_cannot_be_attached(client, db, user):
    db.add(Device(serial="REG-0006", status=DeviceStatus.ACTIVE.value))
    db.flush()
    assert _register(client, user, "REG-0006").status_code == 404


def test_register_twice_is_refused_and_adds_nothing(client, db, user):
    register_allowed_board(db, "REG-0003")
    db.flush()
    assert _register(client, user, "REG-0003").status_code == 201
    assert _register(client, user, "REG-0003").status_code == 400

    assert db.query(Device).filter(Device.serial == "REG-0003").count() == 1
    assert db.query(AuditEvent).filter(AuditEvent.action == "vehicle.registered").count() == 1


def test_audit_entry_holds_no_secret(client, db, user):
    register_allowed_board(db, "REG-0004")
    db.flush()
    _register(client, user, "REG-0004")
    event = db.query(AuditEvent).filter(AuditEvent.action == "vehicle.registered").one()
    flat = str(event.details).lower() + (event.actor_id or "")
    assert "token" not in flat and "password" not in flat and "bearer" not in flat

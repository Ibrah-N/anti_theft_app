"""Step 1.7: the backend only listens to boards the registry allows."""

import importlib.util
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from app.models.alert import Alert
from app.models.audit_event import AuditEvent
from app.models.device import (
    CertificatePurpose,
    Device,
    DeviceCertificate,
    DeviceStatus,
)
from app.models.gps_reading import GPSReading
from app.models.user import UserRole
from app.services import board_gate, mqtt_handlers
from app.services.mqtt_service import mqtt_service
from tests.conftest import auth_headers_for, register_allowed_board

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "acl_sync_for_gate_test", REPO / "tools" / "revocation" / "acl_sync.py"
)
assert _spec and _spec.loader
acl_sync = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = acl_sync
_spec.loader.exec_module(acl_sync)

NOW = datetime.now(UTC)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def add_board(db, serial, status="active", *, cert="live"):
    """cert: live | revoked | expired | birth-only | none"""
    device = Device(serial=serial, hardware_revision="A", status=status)
    db.add(device)
    db.flush()
    if cert == "none":
        return device
    purpose = CertificatePurpose.BIRTH if cert == "birth-only" else CertificatePurpose.OPERATING
    after = NOW - timedelta(days=1) if cert == "expired" else NOW + timedelta(days=200)
    before = NOW - timedelta(days=300) if cert == "expired" else NOW - timedelta(days=1)
    db.add(
        DeviceCertificate(
            device_id=device.id,
            purpose=purpose.value,
            cert_serial=f"{abs(hash(serial)):x}",
            fingerprint_sha256=f"{abs(hash(serial)):064x}"[:64],
            not_before=before,
            not_after=after,
            revoked_at=NOW - timedelta(hours=1) if cert == "revoked" else None,
        )
    )
    db.flush()
    return device


# ── the rule ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("status", "cert", "allowed"),
    [
        ("active", "live", True),
        ("unclaimed", "live", True),
        ("manufactured", "live", False),
        ("stolen", "live", False),
        ("retired", "live", False),
        ("active", "revoked", False),
        ("active", "expired", False),
        ("active", "birth-only", False),
        ("active", "none", False),
    ],
)
def test_the_rule(db, status, cert, allowed):
    add_board(db, "STG-000001", status, cert=cert)
    assert board_gate.lookup(db, "STG-000001").allowed is allowed


def test_a_board_that_is_not_in_the_registry_is_refused(db):
    verdict = board_gate.lookup(db, "ESP32_001")
    assert not verdict.allowed and verdict.reason == "not in the registry"


def test_the_backend_and_the_broker_agree_on_who_is_allowed(db):
    """One rule, two implementations (SQL for the broker's sync, ORM here): they must match."""
    cases = [
        (f"STG-{n:06d}", status, cert)
        for n, (status, cert) in enumerate(
            (s, c)
            for s in ("manufactured", "unclaimed", "active", "stolen", "retired")
            for c in ("live", "revoked", "expired", "birth-only", "none")
        )
    ]
    for serial, status, cert in cases:
        add_board(db, serial, status, cert=cert)
    db.commit()
    broker_list = {row[0] for row in db.execute(text(acl_sync.SQL))}
    backend_list = {serial for serial, _s, _c in cases if board_gate.lookup(db, serial).allowed}
    assert backend_list == broker_list
    assert len(broker_list) == 2  # unclaimed+live and active+live: the test really tests both


# ── the memory ───────────────────────────────────────────────────────────────
def test_an_answer_is_remembered_for_fifteen_seconds_then_asked_again(db):
    clock = Clock()
    gate = board_gate.BoardGate(clock)
    device = add_board(db, "STG-000002")
    assert gate.check(db, "STG-000002").allowed
    device.status = DeviceStatus.STOLEN.value
    db.flush()
    clock.now += 14
    assert gate.check(db, "STG-000002").allowed  # still the remembered answer
    clock.now += 2
    assert not gate.check(db, "STG-000002").allowed  # asked again


def test_a_change_made_through_this_backend_is_noticed_at_once(db):
    gate = board_gate.BoardGate(Clock())
    device = add_board(db, "STG-000003")
    assert gate.check(db, "STG-000003").allowed
    device.status = DeviceStatus.STOLEN.value
    db.flush()
    gate.invalidate("STG-000003")
    assert not gate.check(db, "STG-000003").allowed


def test_an_unknown_board_is_remembered_too_and_recovers_when_registered(db):
    clock = Clock()
    gate = board_gate.BoardGate(clock)
    assert not gate.check(db, "STG-000004").allowed
    add_board(db, "STG-000004")
    assert not gate.check(db, "STG-000004").allowed  # remembered for 15 s
    clock.now += 16
    assert gate.check(db, "STG-000004").allowed


def test_the_memory_has_a_size_limit(db, monkeypatch):
    monkeypatch.setattr(board_gate, "MAX_ENTRIES", 5)
    gate = board_gate.BoardGate(Clock())
    for n in range(40):
        gate.check(db, f"junk-{n}")
    assert len(gate._answers) <= 5


# ── when the registry cannot answer ──────────────────────────────────────────
def test_if_the_database_is_down_the_last_answer_serves_for_a_minute_then_the_answer_is_no(
    db, monkeypatch
):
    clock = Clock()
    gate = board_gate.BoardGate(clock)
    add_board(db, "STG-000005")
    assert gate.check(db, "STG-000005").allowed

    def broken(_db, _serial):
        raise OSError("database down")

    monkeypatch.setattr(board_gate, "lookup", broken)
    clock.now += 30
    assert gate.check(db, "STG-000005").allowed  # the board was fine 30 s ago
    clock.now += 40
    refused = gate.check(db, "STG-000005")
    assert not refused.allowed and refused.reason == "registry unavailable"


def test_if_the_database_is_down_a_board_never_seen_is_refused(db, monkeypatch):
    monkeypatch.setattr(board_gate, "lookup", lambda _d, _s: (_ for _ in ()).throw(OSError("x")))
    assert not board_gate.BoardGate(Clock()).check(db, "STG-000006").allowed


# ── incoming messages ────────────────────────────────────────────────────────
def armed_vehicle(db, make_user, make_vehicle):
    return make_vehicle(make_user(), is_armed=True)


GPS = {"lat": 24.86, "lng": 67.0, "speed": 30, "ts": 1}


def test_a_message_from_an_allowed_board_is_processed(db, make_user, make_vehicle):
    vehicle = armed_vehicle(db, make_user, make_vehicle)
    mqtt_handlers.handle_mqtt_message("gps", vehicle.device_id, dict(GPS))
    assert db.query(GPSReading).filter(GPSReading.vehicle_id == vehicle.id).count() == 1


@pytest.mark.parametrize("status", ["stolen", "retired", "manufactured"])
def test_a_message_from_a_blocked_board_changes_nothing(db, make_user, make_vehicle, status):
    vehicle = armed_vehicle(db, make_user, make_vehicle)
    db.query(Device).filter(Device.serial == vehicle.device_id).update({"status": status})
    db.commit()
    before = (db.query(GPSReading).count(), db.query(Alert).count())
    mqtt_handlers.handle_mqtt_message("gps", vehicle.device_id, dict(GPS))
    mqtt_handlers.handle_mqtt_message("sensors", vehicle.device_id, {"zone_fl": True})
    mqtt_handlers.handle_mqtt_message("status", vehicle.device_id, {"battery": 50})
    db.expire_all()
    assert (db.query(GPSReading).count(), db.query(Alert).count()) == before


def test_a_vehicle_whose_board_is_not_in_the_registry_gets_nothing(db, make_user, make_vehicle):
    vehicle = armed_vehicle(db, make_user, make_vehicle)
    db.query(DeviceCertificate).delete()
    db.query(Device).filter(Device.serial == vehicle.device_id).delete()
    db.commit()
    mqtt_handlers.handle_mqtt_message("gps", vehicle.device_id, dict(GPS))
    assert db.query(GPSReading).count() == 0


def test_a_revoked_certificate_stops_the_boards_messages(db, make_user, make_vehicle):
    vehicle = armed_vehicle(db, make_user, make_vehicle)
    db.query(DeviceCertificate).update({"revoked_at": NOW})
    db.commit()
    mqtt_handlers.handle_mqtt_message("gps", vehicle.device_id, dict(GPS))
    assert db.query(GPSReading).count() == 0


def test_a_flood_from_a_blocked_board_writes_one_log_line_a_minute(
    db, make_user, make_vehicle, caplog
):
    vehicle = armed_vehicle(db, make_user, make_vehicle)
    db.query(Device).filter(Device.serial == vehicle.device_id).update({"status": "stolen"})
    db.commit()
    with caplog.at_level(logging.WARNING, logger="app.services.board_gate"):
        for _ in range(50):
            mqtt_handlers.handle_mqtt_message("gps", vehicle.device_id, dict(GPS))
    assert sum("Blocked" in r.message for r in caplog.records) == 1


def test_a_hostile_device_id_cannot_break_the_log_line(caplog):
    gate = board_gate.BoardGate(Clock())
    with caplog.at_level(logging.WARNING, logger="app.services.board_gate"):
        gate.log_blocked("x" * 10_000 + "\nFAKE LINE", board_gate.Verdict(False, "r"), "a message")
    assert len(caplog.records[0].args[1]) <= 100  # type: ignore[index]


# ── commands going out ───────────────────────────────────────────────────────
def test_commands_reach_an_allowed_board_and_not_a_blocked_one(
    client, db, make_user, make_vehicle, mqtt
):
    owner = make_user()
    vehicle = make_vehicle(owner)
    headers = auth_headers_for(owner)
    ok = client.post("/api/vehicle/engine", json={"state": True}, headers=headers)
    assert ok.status_code == 200 and mqtt.published

    mqtt.published.clear()
    db.query(Device).filter(Device.serial == vehicle.device_id).update({"status": "stolen"})
    db.commit()
    board_gate.gate.invalidate()
    blocked = client.post("/api/vehicle/engine", json={"state": True}, headers=headers)
    assert blocked.status_code == 409
    assert blocked.json() == {"detail": "This device is not available"}
    assert not mqtt.published  # nothing was sent


def test_every_kind_of_command_is_guarded(db, make_user, make_vehicle, mqtt):
    """All 12 publish methods go through the same checkpoint."""
    vehicle = make_vehicle(make_user())
    db.query(Device).filter(Device.serial == vehicle.device_id).update({"status": "retired"})
    db.commit()
    calls = [
        lambda d: mqtt_service.publish_engine_command(d, True),
        lambda d: mqtt_service.publish_fuel_command(d, True),
        lambda d: mqtt_service.publish_lock_command(d, True),
        lambda d: mqtt_service.publish_mirror_command(d, "left", True),
        lambda d: mqtt_service.publish_start_command(d, True),
        lambda d: mqtt_service.publish_ac_command(d, True),
        lambda d: mqtt_service.publish_arm_command(d, True),
        lambda d: mqtt_service.publish_camera_start_command(d, "call-1"),
        lambda d: mqtt_service.publish_camera_stop_command(d, "call-1"),
        lambda d: mqtt_service.publish_webrtc_answer(d, "sdp", "call-1"),
        lambda d: mqtt_service.publish_webrtc_ice(d, {"candidate": "c"}, "call-1"),
        lambda d: mqtt_service.publish_gps_request(d),
    ]
    assert len(calls) == 12
    for call in calls:
        with pytest.raises(board_gate.BoardNotAllowed):
            call(vehicle.device_id)
    assert not mqtt.published


# ── administrator actions are felt at once ───────────────────────────────────
def test_blocking_a_board_stops_its_messages_immediately_not_after_fifteen_seconds(
    client, db, make_user, make_vehicle
):
    admin = make_user(role=UserRole.ADMIN.value)
    vehicle = make_vehicle(make_user(), is_armed=True)
    mqtt_handlers.handle_mqtt_message("gps", vehicle.device_id, dict(GPS))  # fills the memory
    assert db.query(GPSReading).count() == 1

    response = client.post(
        f"/api/admin/devices/{vehicle.device_id}/status",
        json={"status": "stolen", "reason": "reported by the owner"},
        headers=auth_headers_for(admin),
    )
    assert response.status_code == 200
    mqtt_handlers.handle_mqtt_message("gps", vehicle.device_id, dict(GPS))
    db.expire_all()
    assert db.query(GPSReading).count() == 1  # the second message was dropped
    assert db.query(AuditEvent).filter(AuditEvent.action == "device.status_changed").count() == 1


def test_revoking_the_certificate_is_felt_at_once_too(client, db, make_user, make_vehicle):
    admin = make_user(role=UserRole.ADMIN.value)
    vehicle = make_vehicle(make_user(), is_armed=True)
    mqtt_handlers.handle_mqtt_message("gps", vehicle.device_id, dict(GPS))
    response = client.post(
        f"/api/admin/devices/{vehicle.device_id}/certificates/operating/revoke",
        json={"reason": "key extracted from a board"},
        headers=auth_headers_for(admin),
    )
    assert response.status_code == 200
    mqtt_handlers.handle_mqtt_message("gps", vehicle.device_id, dict(GPS))
    db.expire_all()
    assert db.query(GPSReading).count() == 1


def test_helper_registers_a_board_the_gate_accepts(db):
    register_allowed_board(db, "STG-000009")
    db.flush()
    assert board_gate.lookup(db, "STG-000009").allowed

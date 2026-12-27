"""Step 1.6a: the administrator's controls: block a stolen board, restore it, retire it, revoke a
certificate. Everything is audited, and repeating a call changes nothing."""

from datetime import UTC, datetime, timedelta

import pytest

from app.models.audit_event import AuditEvent
from app.models.device import Device, DeviceCertificate, DeviceStatus
from app.models.user import UserRole
from tests.conftest import auth_headers_for

SERIAL = "STG-000001"


@pytest.fixture
def admin_headers(make_user):
    return auth_headers_for(make_user(role=UserRole.ADMIN.value))


def _device(db, status=DeviceStatus.ACTIVE, serial=SERIAL, certs=("birth", "operating")):
    device = Device(serial=serial, hardware_revision="A", status=status.value)
    db.add(device)
    db.flush()
    start = datetime.now(UTC) - timedelta(minutes=5)
    for index, purpose in enumerate(certs):
        db.add(
            DeviceCertificate(
                device_id=device.id,
                purpose=purpose,
                cert_serial=f"0{index}",
                fingerprint_sha256=f"{index + 1:02x}" * 32,
                not_before=start,
                not_after=start + timedelta(days=365),
            )
        )
    db.commit()
    return device


def _status(client, headers, status, reason="reported by the owner", serial=SERIAL):
    return client.post(
        f"/api/admin/devices/{serial}/status",
        json={"status": status, "reason": reason},
        headers=headers,
    )


def _revoke(client, headers, purpose="operating", reason="key suspected", serial=SERIAL):
    return client.post(
        f"/api/admin/devices/{serial}/certificates/{purpose}/revoke",
        json={"reason": reason},
        headers=headers,
    )


def _actions(db, action):
    return db.query(AuditEvent).filter(AuditEvent.action == action).order_by(AuditEvent.id).all()


def _live(db, serial=SERIAL, purpose=None):
    db.expire_all()
    device = db.query(Device).filter(Device.serial == serial).one()
    return [
        c
        for c in device.certificates
        if c.revoked_at is None and (purpose is None or c.purpose == purpose)
    ]


# ── who may call these ───────────────────────────────────────────────────────
@pytest.mark.parametrize("role", [UserRole.USER, UserRole.FACTORY])
def test_only_an_administrator_may_use_these_endpoints(client, db, make_user, role):
    _device(db)
    headers = auth_headers_for(make_user(role=role.value))
    assert _status(client, headers, "stolen").status_code == 403
    assert _revoke(client, headers).status_code == 403
    assert client.get(f"/api/admin/devices/{SERIAL}", headers=headers).status_code == 403
    assert db.query(Device).one().status == "active"  # nothing changed


def test_no_token_is_refused(client, db):
    _device(db)
    assert client.post(f"/api/admin/devices/{SERIAL}/status", json={}).status_code == 401


def test_an_admin_can_look_at_a_device(client, db, admin_headers):
    _device(db)
    body = client.get(f"/api/admin/devices/{SERIAL}", headers=admin_headers).json()
    assert body["serial"] == SERIAL and len(body["certificates"]) == 2
    assert client.get("/api/admin/devices/STG-999999", headers=admin_headers).status_code == 404


# ── blocking (stolen) and restoring ──────────────────────────────────────────
def test_marking_a_board_stolen_keeps_its_certificates_valid(client, db, admin_headers):
    _device(db)
    response = _status(client, admin_headers, "stolen")
    assert response.status_code == 200 and response.json()["status"] == "stolen"
    assert len(_live(db)) == 2  # reversible: nothing was revoked
    (event,) = _actions(db, "device.status_changed")
    assert event.details["from"] == "active" and event.details["to"] == "stolen"
    assert event.details["via"] == "admin" and event.target_id == SERIAL


def test_a_stolen_board_can_be_restored_and_the_trail_shows_both_steps(client, db, admin_headers):
    _device(db)
    _status(client, admin_headers, "stolen")
    restored = _status(client, admin_headers, "active", reason="police recovered it")
    assert restored.status_code == 200 and restored.json()["status"] == "active"
    assert [e.details["to"] for e in _actions(db, "device.status_changed")] == ["stolen", "active"]


def test_repeating_a_status_change_is_harmless(client, db, admin_headers):
    _device(db)
    _status(client, admin_headers, "stolen")
    assert _status(client, admin_headers, "stolen").status_code == 200
    assert len(_actions(db, "device.status_changed")) == 1  # no second audit entry


@pytest.mark.parametrize("start", [DeviceStatus.MANUFACTURED, DeviceStatus.UNCLAIMED])
def test_only_an_active_board_can_be_marked_stolen(client, db, admin_headers, start):
    _device(db, status=start)
    assert _status(client, admin_headers, "stolen").status_code == 409
    assert db.query(Device).one().status == start.value


def test_only_a_stolen_board_can_be_restored(client, db, admin_headers):
    _device(db, status=DeviceStatus.UNCLAIMED)
    assert _status(client, admin_headers, "active").status_code == 409


def test_a_reason_is_required(client, db, admin_headers):
    _device(db)
    assert _status(client, admin_headers, "stolen", reason="").status_code == 422
    assert _status(client, admin_headers, "stolen", reason="  ").status_code == 422
    assert _status(client, admin_headers, "stolen", reason="x").status_code == 422
    assert db.query(Device).one().status == "active"


def test_unknown_statuses_and_devices_are_refused(client, db, admin_headers):
    _device(db)
    assert _status(client, admin_headers, "unclaimed").status_code == 422
    assert _status(client, admin_headers, "manufactured").status_code == 422
    assert _status(client, admin_headers, "stolen", serial="STG-999999").status_code == 404


# ── retiring ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("start", list(DeviceStatus)[:-1])
def test_retiring_revokes_every_live_certificate(client, db, admin_headers, start):
    _device(db, status=start)
    response = _status(client, admin_headers, "retired", reason="scrapped")
    assert response.status_code == 200 and response.json()["status"] == "retired"
    assert _live(db) == []
    reasons = {c["revoke_reason"] for c in response.json()["certificates"]}
    assert reasons == {"admin: scrapped"}
    assert _actions(db, "device.status_changed")[0].details["certificates_revoked"] == 2


def test_a_retired_board_can_never_come_back(client, db, admin_headers):
    _device(db)
    _status(client, admin_headers, "retired", reason="scrapped")
    assert _status(client, admin_headers, "active", reason="oops").status_code == 409
    assert _status(client, admin_headers, "stolen", reason="oops").status_code == 409


def test_retiring_does_not_touch_an_already_revoked_certificate(client, db, admin_headers):
    _device(db)
    _revoke(client, admin_headers, "birth", reason="lost the chip")
    first = db.query(DeviceCertificate).filter_by(purpose="birth").one().revoked_at
    _status(client, admin_headers, "retired", reason="scrapped")
    db.expire_all()
    assert db.query(DeviceCertificate).filter_by(purpose="birth").one().revoked_at == first
    assert _actions(db, "device.status_changed")[0].details["certificates_revoked"] == 1


# ── revoking one certificate ─────────────────────────────────────────────────
def test_revoking_the_operating_certificate_leaves_the_birth_certificate(client, db, admin_headers):
    _device(db)
    response = _revoke(client, admin_headers, "operating")
    assert response.status_code == 200
    assert [c.purpose for c in _live(db)] == ["birth"]
    (event,) = _actions(db, "device.certificate_revoked")
    assert event.details["purpose"] == "operating" and event.details["reason"] == "key suspected"
    assert len(event.details["fingerprint"]) == 64


def test_revoking_twice_changes_nothing_and_audits_once(client, db, admin_headers):
    _device(db)
    _revoke(client, admin_headers)
    assert _revoke(client, admin_headers).status_code == 200
    assert len(_actions(db, "device.certificate_revoked")) == 1


def test_revoking_a_certificate_the_board_never_had_is_a_404(client, db, admin_headers):
    _device(db, certs=("birth",))
    assert _revoke(client, admin_headers, "operating").status_code == 404


def test_revoking_needs_a_reason_and_a_real_kind(client, db, admin_headers):
    _device(db)
    assert _revoke(client, admin_headers, reason="").status_code == 422
    assert _revoke(client, admin_headers, purpose="root").status_code == 422
    assert len(_live(db)) == 2


def test_revoking_does_not_change_the_board_status(client, db, admin_headers):
    _device(db)
    _revoke(client, admin_headers)
    assert db.query(Device).one().status == "active"

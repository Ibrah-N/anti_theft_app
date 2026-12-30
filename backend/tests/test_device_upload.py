# tests/test_device_upload.py
#
# End-to-end tests for the camera's event-clip upload: real ffmpeg-made video
# segments go in, one playable MP4 must come out in the gallery.

import hashlib
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.core.config import settings
from app.models.clip_upload import ClipUpload
from app.models.device import CertificatePurpose, DeviceCertificate
from app.services import clip_storage
from tests import device_certs
from tests.conftest import register_allowed_board

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


# ── Fixtures ──────────────────────────────────────────────────────────────────
@pytest.fixture(autouse=True)
def media_root(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "MEDIA_ROOT", str(tmp_path / "media"))
    monkeypatch.setattr(settings, "MEDIA_MIN_FREE_BYTES", 0)
    return Path(settings.MEDIA_ROOT)


@pytest.fixture(scope="module")
def segments(tmp_path_factory):
    """Three 2-second H.264 MPEG-TS pieces with identical encoder settings."""
    d = tmp_path_factory.mktemp("segs")
    out = []
    for i in range(3):
        f = d / f"s{i}.ts"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-y",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=160x120:rate=15:duration=2",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-g",
                "15",
                "-f",
                "mpegts",
                str(f),
            ],
            check=True,
        )
        out.append(f.read_bytes())
    return out


@pytest.fixture
def authority(tmp_path, monkeypatch):
    authority = device_certs.Authority(tmp_path)
    monkeypatch.setattr(settings, "OPERATING_TRUST_FILE", str(authority.operating_trust))
    monkeypatch.setattr(settings, "ENROLLMENT_TRUST_FILE", str(authority.enrollment_trust))
    return authority


@pytest.fixture
def vehicle(make_vehicle, user):
    """The vehicle's board has a real, certificate-style name (STG-dddddd)."""
    return make_vehicle(user, device_id="STG-000101")


def board_headers(db, authority, serial):
    """Register a real operating certificate for `serial` and return the headers nginx would send."""
    cert, _ = authority.issue(serial)
    from app.models.device import Device

    device = db.query(Device).filter(Device.serial == serial).one()
    db.add(
        DeviceCertificate(
            device_id=device.id,
            purpose=CertificatePurpose.OPERATING.value,
            cert_serial=format(cert.serial_number, "x"),
            fingerprint_sha256=device_certs.fingerprint(cert),
            not_before=cert.not_valid_before_utc,
            not_after=cert.not_valid_after_utc,
        )
    )
    db.commit()
    return {"X-Device-Cert": device_certs.header_value(cert)}


@pytest.fixture
def device(db, vehicle, authority):
    return board_headers(db, authority, vehicle.device_id)


_counter = {"n": 0}


def new_clip_id():
    _counter["n"] += 1
    return f"testclip-{_counter['n']:04d}"


def put_seg(client, device, clip, idx, data, **extra):
    return client.put(
        f"/api/device/clips/{clip}/segments/{idx}",
        content=data,
        headers={**device, "Content-Type": "application/octet-stream", **extra},
    )


def start(client, device, clip, **kw):
    return client.post("/api/device/clips", json={"client_clip_id": clip, **kw}, headers=device)


def probe(path):
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=format_name,duration",
            "-of",
            "default=noprint_wrappers=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    kv = dict(line.split("=", 1) for line in out.strip().splitlines())
    return kv["format_name"], float(kv["duration"])


# ── Authentication ────────────────────────────────────────────────────────────
def test_old_shared_key_is_gone(client, auth_headers):
    assert client.post("/api/device/key", headers=auth_headers).status_code in (404, 405)


def test_device_endpoints_reject_bad_credentials(client, device, authority):
    clip = new_clip_id()
    assert client.post("/api/device/clips", json={"client_clip_id": clip}).status_code == 401
    # the old headers mean nothing any more
    old = {"X-Device-Id": "STG-000101", "X-Device-Key": "vgx_anything"}
    assert start(client, old, clip).status_code == 401
    # a certificate from the wrong tree (the enrollment tree) is refused here
    birth, _ = authority.issue("STG-000101", kind="birth")
    assert (
        start(client, {"X-Device-Cert": device_certs.header_value(birth)}, clip).status_code == 401
    )
    # a good certificate nobody registered is refused
    stranger, _ = authority.issue("STG-000999")
    assert (
        start(client, {"X-Device-Cert": device_certs.header_value(stranger)}, clip).status_code
        == 401
    )
    assert start(client, {"X-Device-Cert": "garbage"}, clip).status_code == 401


# ── Happy path, retries, missing pieces ───────────────────────────────────────
def test_full_flow_produces_playable_gallery_item(
    client, device, auth_headers, segments, media_root, tmp_path
):
    clip = new_clip_id()
    r = start(
        client,
        device,
        clip,
        trigger_reason="door_opened",
        recorded_at=datetime.now(UTC).isoformat(),
    )
    assert r.status_code == 200 and r.json()["status"] == "uploading"
    assert start(client, device, clip).json()["status"] == "uploading"  # repeat start = same clip

    def sha(b: bytes) -> str:
        return hashlib.sha256(b).hexdigest()

    assert (
        put_seg(
            client, device, clip, 0, segments[0], **{"X-Segment-SHA256": sha(segments[0])}
        ).status_code
        == 200
    )
    r = put_seg(client, device, clip, 2, segments[2])
    assert r.json()["segments_received"] == [0, 2]

    # finishing with a piece missing must say exactly which one
    r = client.post(f"/api/device/clips/{clip}/finish", json={"total_segments": 3}, headers=device)
    assert r.status_code == 409 and r.json()["detail"]["missing"] == [1]

    assert put_seg(client, device, clip, 1, segments[1]).status_code == 200
    r = client.post(f"/api/device/clips/{clip}/finish", json={"total_segments": 3}, headers=device)
    assert r.status_code == 200, r.text
    done = r.json()
    assert done["status"] == "complete" and done["media_id"]
    assert done["media"]["source"] == "event" and done["media"]["trigger_reason"] == "door_opened"
    media_id = done["media_id"]

    # repeating finish must NOT create a second gallery item
    again = client.post(
        f"/api/device/clips/{clip}/finish", json={"total_segments": 3}, headers=device
    ).json()
    assert again["media_id"] == media_id

    # it is in the normal gallery the app reads...
    gal = client.get("/api/vehicle/camera/media?media_type=recording", headers=auth_headers).json()
    item = next(m for m in gal["items"] if m["id"] == media_id)
    assert item["source"] == "event"
    assert sum(1 for m in gal["items"] if m.get("trigger_reason") == "door_opened") >= 1

    # ...and the file the app downloads is one real MP4 of about 6 seconds
    f = client.get(f"/api/vehicle/camera/media/{media_id}/file", headers=auth_headers)
    assert f.status_code == 200
    p = tmp_path / "out.mp4"
    p.write_bytes(f.content)
    fmt, dur = probe(p)
    assert "mp4" in fmt
    assert 5.0 < dur < 7.5, dur

    # segment folder is cleaned up
    assert not clip_storage.clip_dir(item_vehicle_id(client, auth_headers), clip).exists()


def item_vehicle_id(client, auth_headers):
    return client.get("/api/vehicle/status", headers=auth_headers).json()["id"]


def test_resending_a_segment_is_harmless(client, device, segments):
    clip = new_clip_id()
    start(client, device, clip)
    a = put_seg(client, device, clip, 0, segments[0]).json()
    b = put_seg(client, device, clip, 0, segments[0]).json()
    assert a["segments_received"] == b["segments_received"] == [0]
    assert a["bytes_received"] == b["bytes_received"] == len(segments[0])
    # status endpoint tells a restarted camera what it still has to send
    s = client.get(f"/api/device/clips/{clip}", headers=device).json()
    assert s["segments_received"] == [0]


def test_partial_finish_joins_what_arrived(client, device, segments):
    clip = new_clip_id()
    start(client, device, clip)
    put_seg(client, device, clip, 0, segments[0])
    put_seg(client, device, clip, 2, segments[2])
    r = client.post(
        f"/api/device/clips/{clip}/finish",
        json={"total_segments": 3, "allow_partial": True},
        headers=device,
    )
    assert r.status_code == 200, r.text
    assert 3.0 < r.json()["media"]["duration_seconds"] < 5.0


# ── Safety limits ─────────────────────────────────────────────────────────────
def test_checksum_mismatch_rejected_and_not_stored(client, device, segments):
    clip = new_clip_id()
    start(client, device, clip)
    r = put_seg(client, device, clip, 0, segments[0], **{"X-Segment-SHA256": "0" * 64})
    assert r.status_code == 422
    assert client.get(f"/api/device/clips/{clip}", headers=device).json()["segments_received"] == []


def test_oversize_segment_rejected_and_no_leftovers(
    client, device, segments, monkeypatch, media_root
):
    monkeypatch.setattr(settings, "CLIP_MAX_SEGMENT_BYTES", 100)
    clip = new_clip_id()
    start(client, device, clip)
    assert put_seg(client, device, clip, 0, segments[0]).status_code == 413
    leftovers = [p for p in media_root.rglob("*") if p.is_file()]
    assert leftovers == [], leftovers


def test_empty_segment_and_bad_index_rejected(client, device):
    clip = new_clip_id()
    start(client, device, clip)
    assert put_seg(client, device, clip, 0, b"").status_code == 422
    assert put_seg(client, device, clip, settings.CLIP_MAX_SEGMENTS, b"x").status_code == 422


def test_bad_clip_ids_rejected(client, device):
    assert start(client, device, "../../etc/passwd").status_code == 422
    assert start(client, device, "short").status_code == 422
    assert client.get("/api/device/clips/has%20space%20in%20it", headers=device).status_code == 422
    assert client.get("/api/device/clips/doesnotexist-0001", headers=device).status_code == 404


def test_clips_are_private_to_their_own_vehicle(client, db, device, segments, authority):
    clip = new_clip_id()
    start(client, device, clip)
    # a second owner with their own vehicle and key
    client.post(
        "/api/auth/register",
        json={
            "email": "other@smartguard.com",
            "phone": "+1111111111",
            "full_name": "Other",
            "password": "secure123",
        },
    )
    tok = client.post(
        "/api/auth/login", json={"email": "other@smartguard.com", "password": "secure123"}
    ).json()["access_token"]
    oh = {"Authorization": f"Bearer {tok}"}
    register_allowed_board(db, "STG-000102")
    db.commit()
    client.post(
        "/api/vehicle/register",
        json={"name": "Other", "reg_number": "OTHER-1", "device_id": "STG-000102"},
        headers=oh,
    )
    other = board_headers(db, authority, "STG-000102")
    assert client.get(f"/api/device/clips/{clip}", headers=other).status_code == 404
    assert put_seg(client, other, clip, 0, segments[0]).status_code == 404


# ── Failure handling ──────────────────────────────────────────────────────────
def test_abort_then_restart(client, device, segments, auth_headers):
    clip = new_clip_id()
    start(client, device, clip)
    put_seg(client, device, clip, 0, segments[0])
    r = client.delete(f"/api/device/clips/{clip}", headers=device)
    assert r.status_code == 200 and r.json()["status"] == "aborted"
    assert put_seg(client, device, clip, 0, segments[0]).status_code == 409
    r = start(client, device, clip)  # same id, start over
    assert r.json()["status"] == "uploading" and r.json()["segments_received"] == []


def test_corrupt_segment_fails_cleanly_then_retry_succeeds(client, device, segments):
    clip = new_clip_id()
    start(client, device, clip)
    put_seg(client, device, clip, 0, b"this is not video data at all" * 50)
    r = client.post(f"/api/device/clips/{clip}/finish", json={"total_segments": 1}, headers=device)
    assert r.status_code == 500
    assert client.get(f"/api/device/clips/{clip}", headers=device).json()["status"] == "failed"
    put_seg(client, device, clip, 0, segments[0])  # camera resends a good piece
    r = client.post(f"/api/device/clips/{clip}/finish", json={"total_segments": 1}, headers=device)
    assert r.status_code == 200 and r.json()["status"] == "complete"


def test_cannot_abort_a_clip_already_in_the_gallery(client, device, segments):
    clip = new_clip_id()
    start(client, device, clip)
    put_seg(client, device, clip, 0, segments[0])
    client.post(f"/api/device/clips/{clip}/finish", json={"total_segments": 1}, headers=device)
    assert client.delete(f"/api/device/clips/{clip}", headers=device).status_code == 409


# ── Housekeeping ──────────────────────────────────────────────────────────────
def test_sane_time():
    now = datetime.now(UTC)
    assert abs((clip_storage.sane_time(datetime(1970, 1, 1, tzinfo=UTC)) - now).total_seconds()) < 5
    assert abs((clip_storage.sane_time(now + timedelta(days=3)) - now).total_seconds()) < 5
    recent = now - timedelta(hours=2)
    assert clip_storage.sane_time(recent) == recent
    assert abs((clip_storage.sane_time(None) - now).total_seconds()) < 5


def test_stale_upload_sweep(client, device, segments, auth_headers, db):
    clip = new_clip_id()
    start(client, device, clip)
    put_seg(client, device, clip, 0, segments[0])
    vid = item_vehicle_id(client, auth_headers)
    assert clip_storage.clip_dir(vid, clip).exists()

    row = db.query(ClipUpload).filter(ClipUpload.client_clip_id == clip).one()
    row.updated_at = datetime.now(UTC) - timedelta(hours=settings.CLIP_STALE_HOURS + 1)
    db.commit()

    clip_storage.sweep_stale_clip_uploads()
    assert not clip_storage.clip_dir(vid, clip).exists()
    assert client.get(f"/api/device/clips/{clip}", headers=device).json()["status"] == "aborted"


# ── Step 3: gallery refresh notification ──────────────────────────────────────
def test_finish_notifies_app_once(client, device, segments, monkeypatch):
    import app.routes.device as device_routes

    calls = []
    monkeypatch.setattr(
        device_routes, "notify_clip_ready", lambda vid, payload: calls.append((vid, payload))
    )
    clip = new_clip_id()
    start(client, device, clip, trigger_reason="glass_break")
    put_seg(client, device, clip, 0, segments[0])
    assert (
        client.post(
            f"/api/device/clips/{clip}/finish", json={"total_segments": 1}, headers=device
        ).status_code
        == 200
    )
    client.post(
        f"/api/device/clips/{clip}/finish", json={"total_segments": 1}, headers=device
    )  # repeat
    assert len(calls) == 1
    assert calls[0][1]["source"] == "event" and calls[0][1]["trigger_reason"] == "glass_break"
    assert calls[0][1]["media_id"]


def test_notify_clip_ready_broadcasts(client, vehicle, broadcasts, monkeypatch):
    from app.services import mqtt_handlers

    pushes = []
    monkeypatch.setattr(
        mqtt_handlers, "_send_push_notification", lambda db, v, t, b: pushes.append((t, b))
    )

    mqtt_handlers.notify_clip_ready(vehicle.id, {"media_id": 9, "trigger_reason": "door_opened"})

    assert broadcasts == [
        (
            vehicle.id,
            {"type": "clip_ready", "payload": {"media_id": 9, "trigger_reason": "door_opened"}},
        )
    ]
    assert pushes == [("Event video ready", "Recording after: door opened")]

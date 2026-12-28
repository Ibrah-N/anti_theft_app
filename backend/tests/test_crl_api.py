"""Step 1.6b: the server side of revocation lists: /api/crl.

The server never signs. These tests act as the provisioning computer: they sign lists with a
throwaway Operating CA and upload them, then check what the server accepts, refuses and reports.
"""

import datetime as dt
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization

from app.core.config import settings
from app.models.audit_event import AuditEvent
from app.models.crl_publication import CrlPublication
from app.models.device import Device, DeviceCertificate
from app.models.user import UserRole
from tests.conftest import auth_headers_for

TOOLS = Path(__file__).resolve().parents[2] / "tools"
sys.path.insert(0, str(TOOLS / "pki"))
import crl  # noqa: E402
import pki  # noqa: E402

DAY = dt.timedelta(days=1)


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(microsecond=0)


class Authority:
    """A throwaway operating tree and enrollment tree, and a trust file the server can read."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.operating = self._tree(pki.Purpose.OPERATING)
        self.enrollment = self._tree(pki.Purpose.ENROLLMENT)
        self.trust_path = folder / "operating-trust.pem"
        self.write_trust(self.operating)

    @staticmethod
    def _tree(purpose, generation: int = 1):
        root_key = pki.new_private_key()
        root = pki.create_root("staging", root_key, purpose)
        key = pki.new_private_key()
        ca = pki.create_issuing("staging", purpose, key, root, root_key, generation=generation)
        return root, ca, key

    def write_trust(self, *trees) -> None:
        pem = b"".join(
            cert.public_bytes(serialization.Encoding.PEM) for tree in trees for cert in tree[:2]
        )
        self.trust_path.write_bytes(pem)

    def sign(self, serials=(), *, tree=None, at=None, **kwargs) -> str:
        root, ca, key = tree or self.operating
        entries = [crl.RevokedEntry(s, now() - dt.timedelta(minutes=1)) for s in serials]
        return crl.build_crl(ca, key, entries, now=at or now(), **kwargs).decode()


@pytest.fixture
def authority(tmp_path, monkeypatch) -> Authority:
    authority = Authority(tmp_path)
    monkeypatch.setattr(settings, "OPERATING_TRUST_FILE", str(authority.trust_path))
    return authority


@pytest.fixture
def factory_headers(make_user):
    return auth_headers_for(make_user(role=UserRole.FACTORY.value))


@pytest.fixture
def admin_headers(make_user):
    return auth_headers_for(make_user(role=UserRole.ADMIN.value))


def add_certificate(db, device_serial, cert_serial, *, purpose="operating", revoked=True, days=300):
    device = db.query(Device).filter(Device.serial == device_serial).first()
    if device is None:
        device = Device(serial=device_serial, hardware_revision="A", status="active")
        db.add(device)
        db.flush()
    start = now() - dt.timedelta(days=5)
    db.add(
        DeviceCertificate(
            device_id=device.id,
            purpose=purpose,
            cert_serial=cert_serial,
            fingerprint_sha256=f"{abs(hash((device_serial, cert_serial, purpose))):064x}"[:64],
            not_before=start,
            not_after=now() + dt.timedelta(days=days),
            revoked_at=now() - dt.timedelta(hours=1) if revoked else None,
            revoke_reason="test" if revoked else None,
        )
    )
    db.commit()


def upload(client, headers, pem: str):
    return client.post("/api/crl", json={"pem": pem}, headers=headers)


def audit(db, action="crl.published"):
    return db.query(AuditEvent).filter(AuditEvent.action == action).order_by(AuditEvent.id).all()


# ── who may call these ───────────────────────────────────────────────────────
def test_an_ordinary_user_is_refused_everywhere(client, db, make_user, authority):
    headers = auth_headers_for(make_user(role=UserRole.USER.value))
    assert client.get("/api/crl/revoked", headers=headers).status_code == 403
    assert client.get("/api/crl/status", headers=headers).status_code == 403
    assert upload(client, headers, authority.sign()).status_code == 403
    assert db.query(CrlPublication).count() == 0


def test_no_token_is_refused(client, authority):
    assert client.get("/api/crl/revoked").status_code == 401
    assert client.post("/api/crl", json={"pem": "x" * 200}).status_code == 401


@pytest.mark.parametrize("fixture", ["factory_headers", "admin_headers"])
def test_factory_and_admin_accounts_may_publish(client, authority, request, fixture):
    headers = request.getfixturevalue(fixture)
    assert upload(client, headers, authority.sign()).status_code == 200


# ── which certificates must go on a list ─────────────────────────────────────
def test_only_revoked_unexpired_operating_certificates_are_listed(
    client, db, factory_headers, authority
):
    add_certificate(db, "STG-000001", "abc123")  # revoked operating: LISTED
    add_certificate(db, "STG-000002", "ABC124")  # revoked operating (upper-case hex): listed lower
    add_certificate(db, "STG-000003", "def456", revoked=False)  # still valid: not listed
    add_certificate(db, "STG-000004", "0a0a", purpose="birth")  # birth certificates are not on it
    add_certificate(db, "STG-000005", "0b0b", days=-2)  # revoked but already expired: not needed
    add_certificate(db, "STG-000006", "not-hex!")  # cannot be put on a list: counted
    body = client.get("/api/crl/revoked", headers=factory_headers).json()
    assert {c["cert_serial"] for c in body["certificates"]} == {"abc123", "abc124"}
    assert {c["device_serial"] for c in body["certificates"]} == {"STG-000001", "STG-000002"}
    assert body["skipped_invalid"] == 1
    assert body["generated_at"]


# ── uploading a list ─────────────────────────────────────────────────────────
def test_a_good_list_is_stored_and_audited_once(client, db, factory_headers, authority):
    pem = authority.sign([0xABC123, 0xABC124])
    response = upload(client, factory_headers, pem)
    body = response.json()
    assert response.status_code == 200 and body["created"] is True
    assert body["revoked_count"] == 2 and body["issuer"].startswith("CN=AGIES Operating CA G1")
    row = db.query(CrlPublication).one()
    assert row.crl_number == body["number"] and row.pem.strip() == pem.strip()
    (event,) = audit(db)
    assert event.details["revoked_count"] == 2 and event.details["number"] == body["number"]


def test_sending_the_same_list_again_changes_nothing(client, db, factory_headers, authority):
    pem = authority.sign([1])
    assert upload(client, factory_headers, pem).json()["created"] is True
    assert upload(client, factory_headers, pem).json()["created"] is False
    assert db.query(CrlPublication).count() == 1 and len(audit(db)) == 1


def test_a_newer_list_is_accepted_and_an_older_one_never_is(client, db, factory_headers, authority):
    newer = authority.sign([1], number=2000)
    older = authority.sign([], number=1000)  # fewer cancellations: this is the replay attack
    assert upload(client, factory_headers, newer).status_code == 200
    refused = upload(client, factory_headers, older)
    assert refused.status_code == 409 and "older" in refused.json()["detail"]
    assert upload(client, factory_headers, authority.sign([1, 2], number=3000)).status_code == 200
    assert [r.crl_number for r in db.query(CrlPublication).order_by(CrlPublication.id)] == [
        2000,
        3000,
    ]


def test_a_different_list_that_reuses_a_number_is_refused(client, db, factory_headers, authority):
    assert upload(client, factory_headers, authority.sign([1], number=77)).status_code == 200
    clash = upload(client, factory_headers, authority.sign([1, 2], number=77))
    assert clash.status_code == 409 and "already stored" in clash.json()["detail"]


def test_a_list_signed_by_someone_else_is_refused(client, db, factory_headers, authority):
    other_key = pki.new_private_key()
    root, ca, key = authority.operating
    forged = (
        x509.CertificateRevocationListBuilder()
        .issuer_name(ca.subject)
        .last_update(now() - dt.timedelta(minutes=5))
        .next_update(now() + 30 * DAY)
        .add_extension(x509.CRLNumber(5), critical=False)
        .sign(other_key, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
        .decode()
    )
    response = upload(client, factory_headers, forged)
    assert response.status_code == 422 and "signature" in response.json()["detail"]
    assert db.query(CrlPublication).count() == 0


def test_the_enrollment_trees_list_is_refused(client, factory_headers, authority):
    response = upload(client, factory_headers, authority.sign(tree=authority.enrollment))
    assert response.status_code == 422 and "not issued by one of our" in response.json()["detail"]


def test_an_expired_or_future_dated_list_is_refused(client, db, factory_headers, authority):
    old = authority.sign(at=now() - 90 * DAY, validity_days=60)
    future = authority.sign(at=now() + 3 * DAY)
    assert "expired" in upload(client, factory_headers, old).json()["detail"]
    assert "future" in upload(client, factory_headers, future).json()["detail"]
    assert db.query(CrlPublication).count() == 0


def test_junk_is_refused(client, factory_headers, authority):
    assert upload(client, factory_headers, "x" * 500).status_code == 422
    assert upload(client, factory_headers, "short").status_code == 422
    assert upload(client, factory_headers, "x" * 2_200_000).status_code == 422


def test_only_the_newest_ten_lists_are_kept(client, db, factory_headers, authority):
    for number in range(1, 14):
        assert upload(client, factory_headers, authority.sign([], number=number)).status_code == 200
    kept = sorted(r.crl_number for r in db.query(CrlPublication))
    assert kept == list(range(4, 14))


# ── when the server is not set up for it ─────────────────────────────────────
def test_without_a_trust_file_the_server_says_so_and_stores_nothing(
    client, db, factory_headers, authority, monkeypatch
):
    monkeypatch.setattr(settings, "OPERATING_TRUST_FILE", "")
    response = upload(client, factory_headers, authority.sign())
    assert response.status_code == 503 and "not configured" in response.json()["detail"]
    assert client.get("/api/crl/status", headers=factory_headers).status_code == 503
    assert db.query(CrlPublication).count() == 0


def test_a_missing_or_wrong_trust_file_is_a_clear_503(
    client, factory_headers, authority, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "OPERATING_TRUST_FILE", str(tmp_path / "nope.pem"))
    assert upload(client, factory_headers, authority.sign()).status_code == 503
    root_only = tmp_path / "root-only.pem"
    root_only.write_bytes(authority.operating[0].public_bytes(serialization.Encoding.PEM))
    monkeypatch.setattr(settings, "OPERATING_TRUST_FILE", str(root_only))
    assert "no issuing CA" in upload(client, factory_headers, authority.sign()).json()["detail"]


# ── the status report ────────────────────────────────────────────────────────
def test_status_before_any_list_asks_for_one(client, db, factory_headers, authority):
    add_certificate(db, "STG-000001", "abc123")
    body = client.get("/api/crl/status", headers=factory_headers).json()
    assert body["issuers"][0]["has_list"] is False
    assert body["pending_revocations"] == 1 and body["oldest_days_left"] is None


def test_status_counts_revocations_not_yet_on_the_list(client, db, factory_headers, authority):
    add_certificate(db, "STG-000001", "abc123")
    add_certificate(db, "STG-000002", "abc124")
    upload(client, factory_headers, authority.sign([0xABC123]))  # the second one is missing
    body = client.get("/api/crl/status", headers=factory_headers).json()
    issuer = body["issuers"][0]
    assert issuer["has_list"] and issuer["revoked_count"] == 1
    assert body["pending_revocations"] == 1
    assert 59 <= body["oldest_days_left"] <= 60.1
    upload(
        client,
        factory_headers,
        authority.sign([0xABC123, 0xABC124], number=int(now().timestamp()) + 5),
    )
    assert client.get("/api/crl/status", headers=factory_headers).json()["pending_revocations"] == 0


def test_status_names_every_issuing_ca_that_has_no_list_yet(client, db, factory_headers, authority):
    g2_root_key = pki.new_private_key()
    g2_root = pki.create_root("staging", g2_root_key, pki.Purpose.OPERATING)
    g2_key = pki.new_private_key()
    g2 = pki.create_issuing(
        "staging", pki.Purpose.OPERATING, g2_key, g2_root, g2_root_key, generation=2
    )
    authority.write_trust(authority.operating, (g2_root, g2, g2_key))
    upload(client, factory_headers, authority.sign([5]))  # only generation 1 has a list
    issuers = client.get("/api/crl/status", headers=factory_headers).json()["issuers"]
    assert sorted(i["has_list"] for i in issuers) == [False, True]
    assert {"G1", "G2"} <= {i["subject"].split("CA ")[1].split(" ")[0] for i in issuers}

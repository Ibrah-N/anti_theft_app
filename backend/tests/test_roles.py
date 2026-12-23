"""Step 1.3: roles, privileged logins and who may call what."""

from datetime import UTC, datetime

import jwt
import pytest

from app.core.config import settings
from app.models.audit_event import AuditEvent
from app.models.user import UserRole
from tests.conftest import TEST_PASSWORD, auth_headers_for


def _login(client, email: str):
    return client.post("/api/auth/login", json={"email": email, "password": TEST_PASSWORD})


def _expiry_minutes(token: str) -> float:
    claims = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
    return (datetime.fromtimestamp(claims["exp"], UTC) - datetime.now(UTC)).total_seconds() / 60


# ── roles cannot be self-assigned ────────────────────────────────────────────
@pytest.mark.parametrize("role", ["admin", "factory"])
def test_register_ignores_a_role_in_the_request(client, db, role):
    response = client.post(
        "/api/auth/register",
        json={
            "email": f"sneaky-{role}@example.com",
            "full_name": "Sneaky",
            "password": "secure123",
            "role": role,
        },
    )
    assert response.status_code == 201
    assert response.json()["role"] == "user"


def test_new_users_default_to_the_user_role(make_user):
    assert make_user().role == UserRole.USER


def test_me_shows_the_role(client, make_user):
    admin = make_user(role=UserRole.ADMIN.value)
    response = client.get("/api/auth/me", headers=auth_headers_for(admin))
    assert response.json()["role"] == "admin"


# ── privileged logins get short tokens and no refresh token ──────────────────
def test_normal_login_is_unchanged(client, make_user):
    user = make_user()
    body = _login(client, user.email).json()
    assert body["refresh_token"]
    assert _expiry_minutes(body["access_token"]) > settings.PRIVILEGED_TOKEN_MINUTES + 5


@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.FACTORY])
def test_privileged_login_is_short_and_has_no_refresh_token(client, make_user, role):
    user = make_user(role=role.value)
    body = _login(client, user.email).json()
    assert body["refresh_token"] is None
    assert _expiry_minutes(body["access_token"]) <= settings.PRIVILEGED_TOKEN_MINUTES


@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.FACTORY])
def test_privileged_account_cannot_use_an_old_refresh_token(client, make_user, role):
    """A refresh token issued before the promotion must not keep a privileged session alive."""
    from app.core.security import create_refresh_token

    user = make_user(role=role.value)
    old_refresh = create_refresh_token({"sub": str(user.id)})
    response = client.post("/api/auth/refresh", json={"refresh_token": old_refresh})
    assert response.status_code == 401
    assert "log in again" in response.json()["detail"]


def test_normal_refresh_still_works(client, make_user):
    user = make_user()
    refresh = _login(client, user.email).json()["refresh_token"]
    assert client.post("/api/auth/refresh", json={"refresh_token": refresh}).status_code == 200


def test_privileged_logins_are_audited(client, db, make_user):
    user = make_user(role=UserRole.FACTORY.value)
    _login(client, user.email)
    event = db.query(AuditEvent).filter(AuditEvent.action == "auth.privileged_login").one()
    assert event.actor_id == str(user.id)
    assert event.details == {"role": "factory"}


def test_failed_privileged_logins_are_audited_normal_ones_are_not(client, db, make_user):
    privileged = make_user(role=UserRole.ADMIN.value)
    normal = make_user()
    for account in (privileged, normal):
        client.post("/api/auth/login", json={"email": account.email, "password": "wrong-password"})
    events = db.query(AuditEvent).filter(AuditEvent.action == "auth.privileged_login_failed").all()
    assert [e.actor_id for e in events] == [str(privileged.id)]


def test_the_token_lifetime_is_a_setting(client, make_user, monkeypatch):
    monkeypatch.setattr(settings, "PRIVILEGED_TOKEN_MINUTES", 5)
    user = make_user(role=UserRole.FACTORY.value)
    assert _expiry_minutes(_login(client, user.email).json()["access_token"]) <= 5


# ── the role is checked against the database on every request ────────────────
def test_demotion_takes_effect_immediately(client, db, make_user):
    factory = make_user(role=UserRole.FACTORY.value)
    headers = auth_headers_for(factory)
    assert client.get("/api/factory/devices/STG-000001", headers=headers).status_code == 404

    factory.role = UserRole.USER.value
    db.commit()
    assert client.get("/api/factory/devices/STG-000001", headers=headers).status_code == 403


def test_a_disabled_privileged_account_is_refused(client, db, make_user):
    factory = make_user(role=UserRole.FACTORY.value)
    headers = auth_headers_for(factory)
    factory.is_active = False
    db.commit()
    assert client.get("/api/factory/devices/STG-000001", headers=headers).status_code == 403


# ── who may call what ────────────────────────────────────────────────────────
FACTORY_ROUTES = [
    ("post", "/api/factory/devices", {"serial": "STG-000001", "hardware_revision": "A"}),
    ("get", "/api/factory/devices/STG-000001", None),
    ("post", "/api/factory/devices/STG-000001/status", {"status": "unclaimed"}),
    (
        "post",
        "/api/factory/devices/STG-000001/certificates",
        {
            "purpose": "operating",
            "cert_serial": "01",
            "fingerprint_sha256": "ab" * 32,
            "not_before": "2026-01-01T00:00:00Z",
            "not_after": "2026-12-01T00:00:00Z",
        },
    ),
]


@pytest.mark.parametrize(("method", "path", "body"), FACTORY_ROUTES)
def test_factory_routes_need_a_login(client, method, path, body):
    response = getattr(client, method)(path, **({"json": body} if body else {}))
    assert response.status_code in (401, 403)


@pytest.mark.parametrize(("method", "path", "body"), FACTORY_ROUTES)
@pytest.mark.parametrize("role", [UserRole.USER, UserRole.ADMIN])
def test_only_the_factory_role_may_use_factory_routes(client, make_user, method, path, body, role):
    account = make_user(role=role.value)
    response = getattr(client, method)(
        path, headers=auth_headers_for(account), **({"json": body} if body else {})
    )
    assert response.status_code == 403


def test_a_refused_attempt_is_audited(client, db, make_user):
    account = make_user()
    client.get("/api/factory/devices/STG-000001", headers=auth_headers_for(account))
    event = db.query(AuditEvent).filter(AuditEvent.action == "authz.denied").one()
    assert event.actor_id == str(account.id)
    assert event.target_id == "/api/factory/devices/STG-000001"
    assert event.details == {"role": "user", "required": ["factory"]}


def test_the_audit_route_is_admin_only(client, make_user):
    for role in (UserRole.USER, UserRole.FACTORY):
        account = make_user(role=role.value)
        assert (
            client.get("/api/admin/audit-events", headers=auth_headers_for(account)).status_code
            == 403
        )
    assert client.get("/api/admin/audit-events").status_code in (401, 403)

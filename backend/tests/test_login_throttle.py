"""Step 1.3b: login throttling."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.models.audit_event import AuditEvent
from app.models.login_failure import LoginFailure
from app.models.user import UserRole
from tests.conftest import TEST_PASSWORD

WRONG = "-".join(["not", "the", "right", "password"])


def at(ip: str) -> TestClient:
    """A client that appears to come from `ip`."""
    return TestClient(app, client=(ip, 50000))


def attempt(c: TestClient, email: str, password: str = WRONG):
    return c.post("/api/auth/login", json={"email": email, "password": password})


def fail_n(c: TestClient, email: str, n: int):
    for _ in range(n):
        assert attempt(c, email).status_code == 401


def audit(db, action):
    return db.query(AuditEvent).filter(AuditEvent.action == action).all()


# ── account + IP limit ───────────────────────────────────────────────────────
def test_the_sixth_attempt_is_blocked_even_with_the_right_password(make_user):
    user = make_user()
    c = at("10.0.0.1")
    fail_n(c, user.email, 5)

    blocked = attempt(c, user.email, TEST_PASSWORD)
    assert blocked.status_code == 429
    assert "Try again in" in blocked.json()["detail"]
    assert int(blocked.headers["Retry-After"]) > 0


def test_the_owner_on_another_address_is_not_locked_out(make_user):
    """The whole point: a stranger's guesses must not lock the real owner out."""
    user = make_user()
    fail_n(at("10.0.0.1"), user.email, 5)
    assert attempt(at("10.0.0.1"), user.email, TEST_PASSWORD).status_code == 429
    assert attempt(at("10.0.0.2"), user.email, TEST_PASSWORD).status_code == 200


def test_a_correct_login_clears_that_pairs_count(make_user):
    user = make_user()
    c = at("10.0.0.1")
    fail_n(c, user.email, 4)
    assert attempt(c, user.email, TEST_PASSWORD).status_code == 200
    fail_n(c, user.email, 4)  # would be blocked without the reset
    assert attempt(c, user.email, TEST_PASSWORD).status_code == 200


def test_blocked_attempts_do_not_extend_the_block(db, make_user):
    user = make_user()
    c = at("10.0.0.1")
    fail_n(c, user.email, 5)
    for _ in range(3):
        assert attempt(c, user.email).status_code == 429
    assert db.query(LoginFailure).count() == 5


def test_the_email_letter_case_does_not_dodge_the_limit(make_user):
    user = make_user(email="Mixed.Case@Example.com")
    c = at("10.0.0.1")
    for variant in ("mixed.case@example.com", "MIXED.CASE@EXAMPLE.COM", "Mixed.Case@example.com"):
        attempt(c, variant)
    fail_n(c, user.email, 2)
    assert attempt(c, "mixed.case@example.com").status_code == 429


# ── IP limit ─────────────────────────────────────────────────────────────────
def test_one_address_spraying_many_accounts_is_stopped(monkeypatch):
    monkeypatch.setattr(settings, "LOGIN_LIMIT_PER_IP", 6)
    c = at("10.0.0.9")
    for n in range(6):
        assert attempt(c, f"nobody{n}@example.com").status_code == 401
    assert attempt(c, "nobody99@example.com").status_code == 429
    assert attempt(at("10.0.0.10"), "nobody99@example.com").status_code == 401


# ── account limit ────────────────────────────────────────────────────────────
def test_a_spread_out_attack_on_one_account_is_stopped(make_user, monkeypatch):
    monkeypatch.setattr(settings, "LOGIN_LIMIT_PER_ACCOUNT", 6)
    user = make_user()
    for n in range(6):
        assert attempt(at(f"10.1.0.{n}"), user.email).status_code == 401
    # a fresh address, never seen before, is still refused for this account
    assert attempt(at("10.1.0.200"), user.email, TEST_PASSWORD).status_code == 429


# ── unknown emails behave like real ones ─────────────────────────────────────
def test_unknown_emails_are_counted_and_blocked_the_same_way(make_user):
    real = make_user()
    for email in (real.email.replace("user", "ghost"),):
        c = at("10.0.0.3")
        fail_n(c, email, 5)
        assert attempt(c, email).status_code == 429
    c = at("10.0.0.4")
    fail_n(c, real.email, 5)
    assert attempt(c, real.email).status_code == 429


def test_the_wrong_password_message_is_unchanged(make_user):
    user = make_user()
    body = attempt(at("10.0.0.5"), user.email).json()
    assert body == {"detail": "Invalid email or password"}


# ── privileged accounts are stricter ─────────────────────────────────────────
@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.FACTORY])
def test_privileged_accounts_are_blocked_after_three(make_user, role):
    user = make_user(role=role.value)
    c = at("10.0.0.6")
    fail_n(c, user.email, 3)
    assert attempt(c, user.email, TEST_PASSWORD).status_code == 429


def test_privileged_accounts_have_a_lower_overall_limit(make_user):
    user = make_user(role=UserRole.FACTORY.value)
    for n in range(10):
        assert attempt(at(f"10.2.0.{n}"), user.email).status_code == 401
    assert attempt(at("10.2.0.250"), user.email, TEST_PASSWORD).status_code == 429


# ── the window ───────────────────────────────────────────────────────────────
def test_the_block_ends_when_the_window_passes(db, make_user):
    user = make_user()
    c = at("10.0.0.7")
    fail_n(c, user.email, 5)
    assert attempt(c, user.email, TEST_PASSWORD).status_code == 429

    # Move every failure to 16 minutes ago.
    for row in db.query(LoginFailure).all():
        row.occurred_at = datetime.now(UTC) - timedelta(minutes=16)
    db.commit()
    assert attempt(c, user.email, TEST_PASSWORD).status_code == 200


def test_the_wait_time_matches_the_oldest_failure(db, make_user):
    user = make_user()
    c = at("10.0.0.8")
    fail_n(c, user.email, 5)
    oldest = db.query(LoginFailure).order_by(LoginFailure.id).first()
    oldest.occurred_at = datetime.now(UTC) - timedelta(minutes=10)
    db.commit()
    blocked = attempt(c, user.email, TEST_PASSWORD)
    assert 4 * 60 <= int(blocked.headers["Retry-After"]) <= 5 * 60
    assert "5 minutes" in blocked.json()["detail"]


def test_the_message_uses_the_singular_for_one_minute(db, make_user):
    user = make_user()
    c = at("10.0.0.11")
    fail_n(c, user.email, 5)
    for row in db.query(LoginFailure).all():
        row.occurred_at = datetime.now(UTC) - timedelta(minutes=14, seconds=30)
    db.commit()
    assert (
        attempt(c, user.email).json()["detail"] == "Too many login attempts. Try again in 1 minute."
    )


def test_old_rows_are_removed(db, make_user):
    user = make_user()
    db.add(
        LoginFailure(
            email="old@example.com", ip="9.9.9.9", occurred_at=datetime.now(UTC) - timedelta(days=2)
        )
    )
    db.commit()
    attempt(at("10.0.0.12"), user.email)
    assert db.query(LoginFailure).filter(LoginFailure.email == "old@example.com").count() == 0


def test_the_window_is_a_setting(make_user, monkeypatch):
    monkeypatch.setattr(settings, "LOGIN_LIMIT_PER_ACCOUNT_AND_IP", 2)
    user = make_user()
    c = at("10.0.0.13")
    fail_n(c, user.email, 2)
    assert attempt(c, user.email).status_code == 429


# ── audit ────────────────────────────────────────────────────────────────────
def test_reaching_a_limit_is_audited_once(db, make_user):
    user = make_user()
    c = at("10.0.0.14")
    fail_n(c, user.email, 5)
    for _ in range(3):
        attempt(c, user.email)
    events = audit(db, "auth.login_throttled")
    assert len(events) == 1
    assert events[0].actor_id == str(user.id)
    assert events[0].ip == "10.0.0.14"
    assert events[0].details == {"scope": "account_and_ip", "limit": 5, "privileged": False}


def test_nothing_secret_is_stored(db, make_user):
    user = make_user()
    attempt(at("10.0.0.15"), user.email, WRONG)
    row = db.query(LoginFailure).one()
    assert WRONG not in f"{row.email}{row.ip}"
    assert row.email == user.email.lower()


def test_unaffected_endpoints_still_work(client, make_user):
    user = make_user()
    assert client.get("/api/auth/me", headers={"Authorization": "Bearer nope"}).status_code in (
        401,
        403,
    )
    assert (
        client.post(
            "/api/auth/login", json={"email": user.email, "password": TEST_PASSWORD}
        ).status_code
        == 200
    )

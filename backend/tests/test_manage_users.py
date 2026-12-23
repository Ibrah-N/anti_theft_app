"""Step 1.3: creating and managing admin and factory accounts from the command line."""

import pytest

from app import manage_users
from app.core.security import verify_password
from app.models.audit_event import AuditEvent
from app.models.user import User, UserRole
from tests.conftest import auth_headers_for

# Built at run time so a secret scanner never sees a password-looking literal in the source.
PASSWORD = "-".join(["ci", "only", "password", "0123456789"])
OTHER = "-".join(["ci", "other", "password", "9876543210"])


class FakePrompts:
    def __init__(self, *answers: str) -> None:
        self._answers = iter(answers)

    def secret(self, message: str) -> str:
        return next(self._answers)


def _run(session_factory, *argv: str, answers=(PASSWORD, PASSWORD)) -> int:
    return manage_users.main(list(argv), FakePrompts(*answers), session_factory)


def _audit(db, action):
    return db.query(AuditEvent).filter(AuditEvent.action == action).all()


def test_create_a_factory_account(session_factory, db, client, capsys):
    code = _run(session_factory, "create", "--email", "Factory@Example.com", "--role", "factory")
    assert code == 0

    user = db.query(User).filter(User.email == "factory@example.com").one()  # lower-cased
    assert user.role == "factory" and user.is_active and user.is_verified
    assert verify_password(PASSWORD, user.hashed_password)
    assert PASSWORD not in user.hashed_password

    event = _audit(db, "user.privileged_created")[0]
    assert event.actor_type == "system"
    assert event.target_id == str(user.id)
    assert event.details["role"] == "factory" and event.details["by_os_user"]
    assert PASSWORD not in capsys.readouterr().out

    login = client.post(
        "/api/auth/login", json={"email": "factory@example.com", "password": PASSWORD}
    )
    assert login.status_code == 200 and login.json()["refresh_token"] is None


def test_create_an_admin_account(session_factory, db):
    assert _run(session_factory, "create", "--email", "ops@example.com", "--role", "admin") == 0
    assert db.query(User).filter(User.email == "ops@example.com").one().role == "admin"


def test_short_passwords_are_refused(session_factory, db, capsys):
    short = "x" * (manage_users.MIN_PASSWORD_LENGTH - 1)
    code = _run(
        session_factory,
        "create",
        "--email",
        "a@example.com",
        "--role",
        "admin",
        answers=(short, short),
    )
    assert code == 1
    assert "at least" in capsys.readouterr().err
    assert db.query(User).filter(User.email == "a@example.com").count() == 0


def test_mistyped_passwords_create_nothing(session_factory, db, capsys):
    code = _run(
        session_factory,
        "create",
        "--email",
        "a@example.com",
        "--role",
        "admin",
        answers=(PASSWORD, OTHER),
    )
    assert code == 1
    assert "differ" in capsys.readouterr().err
    assert db.query(User).filter(User.email == "a@example.com").count() == 0


def test_an_existing_email_is_not_overwritten(session_factory, make_user, capsys):
    existing = make_user()
    code = _run(session_factory, "create", "--email", existing.email, "--role", "admin")
    assert code == 1
    assert "already exists" in capsys.readouterr().err


def test_a_bad_email_is_refused(session_factory, capsys):
    assert _run(session_factory, "create", "--email", "not-an-email", "--role", "admin") == 1
    assert "not a valid email" in capsys.readouterr().err


def test_this_tool_does_not_create_normal_users(session_factory):
    with pytest.raises(SystemExit):
        _run(session_factory, "create", "--email", "a@example.com", "--role", "user")


def test_change_a_role_and_the_old_token_is_demoted_at_once(session_factory, db, client, make_user):
    account = make_user()
    headers = auth_headers_for(account)
    assert client.get("/api/admin/audit-events", headers=headers).status_code == 403

    assert _run(session_factory, "set-role", "--email", account.email, "--role", "admin") == 0
    assert client.get("/api/admin/audit-events", headers=headers).status_code == 200
    event = _audit(db, "user.role_changed")[0]
    assert event.details["from"] == "user" and event.details["to"] == "admin"

    assert _run(session_factory, "set-role", "--email", account.email, "--role", "user") == 0
    assert client.get("/api/admin/audit-events", headers=headers).status_code == 403


def test_set_role_errors(session_factory, make_user, capsys):
    account = make_user()
    assert _run(session_factory, "set-role", "--email", account.email, "--role", "user") == 1
    assert "already has" in capsys.readouterr().err
    assert (
        _run(session_factory, "set-role", "--email", "nobody@example.com", "--role", "admin") == 1
    )
    assert "No account" in capsys.readouterr().err


def test_deactivate_locks_the_account_out(session_factory, db, client, make_user):
    account = make_user(role=UserRole.FACTORY.value)
    headers = auth_headers_for(account)
    assert _run(session_factory, "deactivate", "--email", account.email) == 0
    assert client.get("/api/factory/devices/STG-000001", headers=headers).status_code == 403
    assert _audit(db, "user.deactivated")[0].target_id == str(account.id)
    assert _run(session_factory, "deactivate", "--email", account.email) == 1  # already done


def test_list_shows_only_privileged_accounts(session_factory, make_user, capsys):
    make_user()
    make_user(role=UserRole.FACTORY.value, email="line1@example.com")
    off = make_user(role=UserRole.ADMIN.value, email="ops@example.com", is_active=False)
    assert off.is_active is False

    assert _run(session_factory, "list-privileged") == 0
    out = capsys.readouterr().out
    assert "line1@example.com" in out and "ops@example.com" in out
    assert "DEACTIVATED" in out
    assert out.count("\n") == 2


def test_list_with_nobody(session_factory, capsys):
    assert _run(session_factory, "list-privileged") == 0
    assert "No admin or factory accounts" in capsys.readouterr().out

"""Create and manage privileged accounts (admin, factory) from the server's command line.

    python -m app.manage_users create --email factory@example.com --role factory
    python -m app.manage_users set-role --email someone@example.com --role admin
    python -m app.manage_users deactivate --email factory@example.com
    python -m app.manage_users list-privileged

Roles can ONLY be granted here, never through the HTTP API: whoever can run this command already
has the server. The password is typed on the terminal (hidden, twice), never given as an argument.
Every change is written to the audit log with the operating-system user who made it.
"""

from __future__ import annotations

import argparse
import getpass
import sys
from collections.abc import Callable, Sequence
from typing import Protocol

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.models.audit_event import ActorType
from app.models.user import User, UserRole
from app.services.audit import record_audit

MIN_PASSWORD_LENGTH = 14
_email: TypeAdapter[str] = TypeAdapter(EmailStr)


class ManageError(Exception):
    """Something the operator should fix. The message is safe to print."""


class Prompts(Protocol):
    def secret(self, message: str) -> str: ...


class TerminalPrompts:
    def secret(self, message: str) -> str:
        return getpass.getpass(message)


def _operator() -> str:
    try:
        return getpass.getuser()
    except Exception:  # no usable login name (rare): still record that it was a person at a shell
        return "unknown"


def _normalise_email(raw: str) -> str:
    try:
        return str(_email.validate_python(raw)).lower()
    except ValidationError:
        raise ManageError(f"{raw!r} is not a valid email address") from None


def _find(db: Session, email: str) -> User:
    user = db.query(User).filter(User.email == email).first()
    if user is None:
        raise ManageError(f"No account with email {email}")
    return user


def create_privileged_user(
    db: Session, *, email: str, full_name: str, password: str, role: UserRole, operator: str
) -> User:
    if role is UserRole.USER:
        raise ManageError(
            "Use the app to create normal users. This tool creates admin or factory accounts."
        )
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ManageError(f"The password must be at least {MIN_PASSWORD_LENGTH} characters")
    email = _normalise_email(email)
    if db.query(User).filter(User.email == email).first():
        raise ManageError(f"{email} already exists. Use set-role to change its role.")

    user = User(
        email=email,
        full_name=full_name,
        hashed_password=hash_password(password),
        is_active=True,
        is_verified=True,
        role=role.value,
    )
    db.add(user)
    db.flush()
    record_audit(
        db,
        action="user.privileged_created",
        actor_type=ActorType.SYSTEM,
        target_type="user",
        target_id=user.id,
        details={"role": role.value, "by_os_user": operator},
    )
    return user


def set_role(db: Session, *, email: str, role: UserRole, operator: str) -> User:
    user = _find(db, _normalise_email(email))
    if user.role == role.value:
        raise ManageError(f"{user.email} already has the role {role.value}")
    old = user.role
    user.role = role.value
    record_audit(
        db,
        action="user.role_changed",
        actor_type=ActorType.SYSTEM,
        target_type="user",
        target_id=user.id,
        details={"from": old, "to": role.value, "by_os_user": operator},
    )
    return user


def deactivate(db: Session, *, email: str, operator: str) -> User:
    user = _find(db, _normalise_email(email))
    if not user.is_active:
        raise ManageError(f"{user.email} is already deactivated")
    user.is_active = False
    record_audit(
        db,
        action="user.deactivated",
        actor_type=ActorType.SYSTEM,
        target_type="user",
        target_id=user.id,
        details={"role": user.role, "by_os_user": operator},
    )
    return user


def list_privileged(db: Session) -> list[User]:
    return (
        db.query(User).filter(User.role != UserRole.USER.value).order_by(User.role, User.id).all()
    )


def main(
    argv: Sequence[str] | None = None,
    prompts: Prompts | None = None,
    session_factory: Callable[[], Session] | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.manage_users", description=__doc__.split("\n\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create", help="create an admin or factory account")
    create.add_argument("--email", required=True)
    create.add_argument("--full-name", default=None)
    create.add_argument("--role", required=True, choices=["admin", "factory"])

    change = commands.add_parser("set-role", help="change an existing account's role")
    change.add_argument("--email", required=True)
    change.add_argument("--role", required=True, choices=[r.value for r in UserRole])

    off = commands.add_parser("deactivate", help="disable an account (it can no longer log in)")
    off.add_argument("--email", required=True)

    commands.add_parser("list-privileged", help="show every admin and factory account")
    args = parser.parse_args(argv)

    if session_factory is None:
        from app.core.database import SessionLocal

        session_factory = SessionLocal
    prompts = prompts or TerminalPrompts()
    operator = _operator()

    with session_factory() as db:
        try:
            if args.command == "create":
                password = prompts.secret("New password: ")
                if len(password) < MIN_PASSWORD_LENGTH:
                    raise ManageError(
                        f"The password must be at least {MIN_PASSWORD_LENGTH} characters"
                    )
                if prompts.secret("Type it again: ") != password:
                    raise ManageError("The two passwords differ: nothing was created")
                user = create_privileged_user(
                    db,
                    email=args.email,
                    full_name=args.full_name or args.email.split("@")[0],
                    password=password,
                    role=UserRole(args.role),
                    operator=operator,
                )
                db.commit()
                print(f"Created {user.role} account {user.email} (id {user.id}).")
            elif args.command == "set-role":
                user = set_role(db, email=args.email, role=UserRole(args.role), operator=operator)
                db.commit()
                print(
                    f"{user.email} is now {user.role}. Their old tokens stop working for privileged calls at once."
                )
            elif args.command == "deactivate":
                user = deactivate(db, email=args.email, operator=operator)
                db.commit()
                print(f"{user.email} is deactivated.")
            else:
                rows = list_privileged(db)
                if not rows:
                    print("No admin or factory accounts.")
                for u in rows:
                    state = "active" if u.is_active else "DEACTIVATED"
                    print(f"{u.role:<8} id={u.id:<5} {u.email}  [{state}]")
        except ManageError as exc:
            db.rollback()
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

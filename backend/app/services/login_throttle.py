"""Login throttling: limit password guessing without letting strangers lock owners out.

Three limits over a sliding window (defaults in app.core.config):
  * account + IP : the strict one. Someone typing a victim's email five times from
                   their own address blocks only themselves, not the real owner.
  * IP           : one machine trying many accounts.
  * account      : a spread-out attack on one account from many addresses.
Admin and factory accounts use stricter numbers.

How it is used by the login route:
  1. `check()` BEFORE verifying the password. If blocked: 429 and the password is never tested.
  2. `record_failure()` after a wrong password or an unknown email.
  3. `clear_pair()` after a correct password.
Blocked attempts are not counted, so waiting is always enough to get back in.
"""

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.audit_event import ActorType
from app.models.login_failure import LoginFailure
from app.services.audit import record_audit

PURGE_AFTER = timedelta(days=1)


@dataclass(frozen=True)
class Limits:
    pair: int
    ip: int
    account: int


def limits_for(privileged: bool) -> Limits:
    if privileged:
        return Limits(
            pair=settings.LOGIN_LIMIT_PER_ACCOUNT_AND_IP_PRIVILEGED,
            ip=settings.LOGIN_LIMIT_PER_IP,
            account=settings.LOGIN_LIMIT_PER_ACCOUNT_PRIVILEGED,
        )
    return Limits(
        pair=settings.LOGIN_LIMIT_PER_ACCOUNT_AND_IP,
        ip=settings.LOGIN_LIMIT_PER_IP,
        account=settings.LOGIN_LIMIT_PER_ACCOUNT,
    )


def normalize_email(email: str) -> str:
    return email.strip().lower()


def _window() -> timedelta:
    return timedelta(minutes=settings.LOGIN_THROTTLE_WINDOW_MINUTES)


def _scopes(email: str, ip: str, limits: Limits):
    """(name, SQL conditions, limit) for each of the three counters."""
    return (
        ("account_and_ip", (LoginFailure.email == email, LoginFailure.ip == ip), limits.pair),
        ("ip", (LoginFailure.ip == ip,), limits.ip),
        ("account", (LoginFailure.email == email,), limits.account),
    )


def _count(db: Session, conditions, since: datetime) -> int:
    stmt = (
        select(func.count())
        .select_from(LoginFailure)
        .where(*conditions, LoginFailure.occurred_at > since)
    )
    return db.execute(stmt).scalar_one()


def _seconds_until_free(db: Session, conditions, limit: int, now: datetime) -> int:
    """The block lifts when the `limit`-th most recent failure leaves the window."""
    stmt = (
        select(LoginFailure.occurred_at)
        .where(*conditions, LoginFailure.occurred_at > now - _window())
        .order_by(LoginFailure.occurred_at.desc())
        .offset(limit - 1)
        .limit(1)
    )
    pivot = db.execute(stmt).scalar_one_or_none()
    if pivot is None:
        return 0
    return max(1, math.ceil((pivot + _window() - now).total_seconds()))


def check(db: Session, *, email: str, ip: str | None, privileged: bool) -> None:
    """Raise 429 if this attempt is over a limit. Reads only; changes nothing."""
    email, ip = normalize_email(email), ip or "unknown"
    now = datetime.now(UTC)
    since = now - _window()
    wait = 0
    for _name, conditions, limit in _scopes(email, ip, limits_for(privileged)):
        if _count(db, conditions, since) >= limit:
            wait = max(wait, _seconds_until_free(db, conditions, limit, now))
    if wait:
        minutes = max(1, math.ceil(wait / 60))
        unit = "minute" if minutes == 1 else "minutes"
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many login attempts. Try again in {minutes} {unit}.",
            headers={"Retry-After": str(wait)},
        )


def record_failure(
    db: Session, *, email: str, ip: str | None, user_id: int | None, privileged: bool
) -> None:
    """Count a failed attempt. The caller commits. One audit entry when a limit is first reached."""
    email, ip = normalize_email(email), ip or "unknown"
    now = datetime.now(UTC)
    db.add(LoginFailure(email=email, ip=ip, occurred_at=now))
    db.flush()

    since = now - _window()
    for name, conditions, limit in _scopes(email, ip, limits_for(privileged)):
        # Exactly equal: the attempt that reaches the limit is logged once, not every later one.
        if _count(db, conditions, since) == limit:
            record_audit(
                db,
                action="auth.login_throttled",
                actor_type=ActorType.USER,
                actor_id=user_id,
                ip=None if ip == "unknown" else ip,
                details={"scope": name, "limit": limit, "privileged": privileged},
            )

    db.execute(delete(LoginFailure).where(LoginFailure.occurred_at < now - PURGE_AFTER))


def clear_pair(db: Session, *, email: str, ip: str | None) -> None:
    """A correct password wipes this account + IP counter (the other counters stay)."""
    db.execute(
        delete(LoginFailure).where(
            LoginFailure.email == normalize_email(email), LoginFailure.ip == (ip or "unknown")
        )
    )

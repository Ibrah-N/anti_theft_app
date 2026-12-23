"""Write entries to the audit log (table: audit_events).

    record_audit(db, action="vehicle.registered", actor_type=ActorType.USER, actor_id=user.id,
                 target_type="device", target_id=serial, ip=client_ip)

It only adds the row to the session: the caller's commit saves it in the SAME transaction as the
action it describes, so the log can never say something happened that was rolled back.
"""

from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from app.models.audit_event import ActorType, AuditEvent

# `details` is stored forever and shown to admins. Refuse anything that looks like a secret.
_FORBIDDEN_WORDS = ("password", "passwd", "secret", "token", "key", "authorization", "cookie")


def _check_details(details: dict[str, Any]) -> None:
    for name in details:
        lowered = str(name).lower()
        if any(word in lowered for word in _FORBIDDEN_WORDS):
            raise ValueError(f"audit details must not contain secrets (field {name!r})")


def record_audit(
    db: Session,
    *,
    action: str,
    actor_type: ActorType,
    actor_id: str | int | None = None,
    target_type: str | None = None,
    target_id: str | int | None = None,
    ip: str | None = None,
    details: dict[str, Any] | None = None,
) -> AuditEvent:
    details = details or {}
    _check_details(details)
    event = AuditEvent(
        action=action,
        actor_type=actor_type.value,
        actor_id=None if actor_id is None else str(actor_id),
        target_type=target_type,
        target_id=None if target_id is None else str(target_id),
        ip=ip,
        details=details,
    )
    db.add(event)
    return event


def client_ip(request: Request) -> str | None:
    """The caller's address. Behind nginx, uvicorn's --proxy-headers makes this the real client."""
    return request.client.host if request.client else None

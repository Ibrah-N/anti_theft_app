# app/routes/admin.py: operations endpoints (admin role only).
#
# The audit log viewer (1.3) and the revocation controls (1.6a): block a stolen board, restore
# it, retire it, or revoke one certificate. Every change is audited; repeating a call is safe.

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import require_role
from app.models.audit_event import AuditEvent
from app.models.device import CertificatePurpose, DeviceStatus
from app.models.user import User, UserRole
from app.schemas.factory import AdminStatusChange, AuditPage, CertificateRevoke, DeviceOut
from app.services import board_gate, device_registry
from app.services.audit import client_ip
from app.services.device_registry import RegistryError

router = APIRouter()

admin_only = require_role(UserRole.ADMIN)


@router.get("/audit-events", response_model=AuditPage)
def list_audit_events(
    action: str | None = None,
    actor_id: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    before_id: int | None = Query(default=None, ge=1),
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    """Newest first. Page backwards with `before_id` (the `next_before_id` of the last page)."""
    query = db.query(AuditEvent)
    if action:
        query = query.filter(AuditEvent.action == action)
    if actor_id:
        query = query.filter(AuditEvent.actor_id == actor_id)
    if target_type:
        query = query.filter(AuditEvent.target_type == target_type)
    if target_id:
        query = query.filter(AuditEvent.target_id == target_id)
    if before_id:
        query = query.filter(AuditEvent.id < before_id)

    rows = query.order_by(AuditEvent.id.desc()).limit(limit + 1).all()
    page = rows[:limit]
    return AuditPage(
        items=page,
        next_before_id=page[-1].id if len(rows) > limit else None,
    )


def _as_http(exc: RegistryError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


@router.get("/devices/{serial}", response_model=DeviceOut)
def get_device(
    serial: str,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    try:
        return device_registry.get_device(db, serial)
    except RegistryError as exc:
        raise _as_http(exc) from exc


@router.post("/devices/{serial}/status", response_model=DeviceOut)
def change_device_status(
    serial: str,
    request: Request,
    payload: AdminStatusChange,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    """stolen = blocked but reversible; active = restored; retired = permanent (revokes all)."""
    try:
        outcome = device_registry.admin_change_status(
            db,
            serial=serial,
            new_status=DeviceStatus(payload.status),
            reason=payload.reason,
            actor_id=user.id,
            ip=client_ip(request),
        )
    except RegistryError as exc:
        raise _as_http(exc) from exc
    db.commit()
    board_gate.gate.invalidate(serial)  # the backend's own check forgets its old answer
    return outcome.device


@router.post("/devices/{serial}/certificates/{purpose}/revoke", response_model=DeviceOut)
def revoke_device_certificate(
    serial: str,
    purpose: CertificatePurpose,
    request: Request,
    payload: CertificateRevoke,
    user: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    try:
        outcome = device_registry.revoke_certificate(
            db,
            serial=serial,
            purpose=purpose,
            reason=payload.reason,
            actor_id=user.id,
            ip=client_ip(request),
        )
    except RegistryError as exc:
        raise _as_http(exc) from exc
    db.commit()
    board_gate.gate.invalidate(serial)  # the backend's own check forgets its old answer
    return outcome.device

# app/routes/admin.py: operations endpoints (admin role only). Read-only for now.

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import require_role
from app.models.audit_event import AuditEvent
from app.models.user import User, UserRole
from app.schemas.factory import AuditPage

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

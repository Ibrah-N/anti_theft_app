"""The audit log: an append-only record of every security-relevant action.

Rows are never updated or deleted. The migration installs a database trigger that
refuses any UPDATE or DELETE, so even a bug in the application cannot rewrite history.
Never put secrets (passwords, tokens, keys) in `details`: app.services.audit refuses them.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ActorType(StrEnum):
    USER = "user"
    DEVICE = "device"
    SYSTEM = "system"


_ACTOR_VALUES = ", ".join(f"'{a.value}'" for a in ActorType)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        CheckConstraint(f"actor_type IN ({_ACTOR_VALUES})", name="ck_audit_events_actor_type"),
        Index("ix_audit_events_target", "target_type", "target_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    actor_type: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    target_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    target_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    ip: Mapped[str | None] = mapped_column(String(45), nullable=True)  # fits an IPv6 address
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default="{}")

    def __repr__(self) -> str:
        return f"<AuditEvent {self.action} actor={self.actor_type}:{self.actor_id}>"

from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:  # imported only for type checkers; avoids a circular import
    from app.models.vehicle import Vehicle


class UserRole(StrEnum):
    """What an account is allowed to do. Everyone who signs up in the app is a plain USER."""

    USER = "user"
    ADMIN = "admin"  # operations: reads the audit log (more powers arrive in later steps)
    FACTORY = "factory"  # the provisioning PC: registers devices and their certificates


_ROLE_VALUES = ", ".join(f"'{r.value}'" for r in UserRole)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint(f"role IN ({_ROLE_VALUES})", name="ck_users_role"),)

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    phone: Mapped[str] = mapped_column(String(20), unique=True, index=True, nullable=True)
    full_name: Mapped[str] = mapped_column(String(100), nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    # Never set from a request: roles are granted only by `python -m app.manage_users`.
    role: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=UserRole.USER.value
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )

    # Relationship — one user can have one vehicle (expandable later)
    vehicles: Mapped[list["Vehicle"]] = relationship(back_populates="owner")

    def __repr__(self) -> str:
        return f"<User id={self.id} email={self.email}>"

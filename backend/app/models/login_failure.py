"""One row per failed login attempt, kept only for the throttling window.

Used by app.services.login_throttle to limit password guessing. Rows are deleted
as soon as they are older than a day, so this table never holds history.
`email` is stored lower-cased so changing the letter case cannot dodge the limit.
"""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class LoginFailure(Base):
    __tablename__ = "login_failures"
    __table_args__ = (
        Index("ix_login_failures_email_time", "email", "occurred_at"),
        Index("ix_login_failures_ip_time", "ip", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    ip: Mapped[str] = mapped_column(String(45), nullable=False)  # "unknown" if not available
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )

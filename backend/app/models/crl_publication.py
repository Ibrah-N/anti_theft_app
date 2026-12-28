"""A signed revocation list (CRL) uploaded by the provisioning computer (step 1.6b).

The list is signed with the Operating CA key, which the server never holds. The server checks the
signature before storing it, keeps the newest few per issuing CA, and the broker's sync program
installs the newest one. See docs/REVOCATION.md.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class CrlPublication(Base):
    __tablename__ = "crl_publications"
    __table_args__ = (
        # One number per issuing CA, ever: the same list again is a harmless retry, a different list
        # with a used number is refused.
        UniqueConstraint("issuer_fingerprint", "crl_number", name="uq_crl_issuer_number"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    issuer_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)  # the CA's SHA-256
    issuer_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    crl_number: Mapped[int] = mapped_column(BigInteger, nullable=False)
    this_update: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    next_update: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_count: Mapped[int] = mapped_column(Integer, nullable=False)
    pem: Mapped[str] = mapped_column(Text, nullable=False)  # public: a signed list, no secrets
    uploaded_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

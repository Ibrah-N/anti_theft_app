"""A board's request for an operating certificate (step 1.8).

A board that holds a birth certificate sends a certificate request (CSR) to the enrollment endpoint.
The server checks it and writes it down here. It does NOT sign anything: the Operating CA key stays on
the provisioning computer (decision for 1.8; online signing is decided in 1.10 and 5.5). The factory
reads the pending requests, signs them there, and registers the new certificate.
"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class EnrollmentStatus(StrEnum):
    PENDING = "pending"  # waiting to be signed
    SUPERSEDED = "superseded"  # the board sent a newer request
    ISSUED = "issued"  # a certificate was made (set by step 1.10)


class RequestKind(StrEnum):
    ENROLLMENT = "enrollment"  # asked with the BIRTH certificate (first time, or after expiry)
    RENEWAL = "renewal"  # asked with a still-valid OPERATING certificate


_STATUS_VALUES = ", ".join(f"'{s.value}'" for s in EnrollmentStatus)
_KIND_VALUES = ", ".join(f"'{k.value}'" for k in RequestKind)


class EnrollmentRequest(Base):
    __tablename__ = "enrollment_requests"
    __table_args__ = (
        CheckConstraint(f"status IN ({_STATUS_VALUES})", name="ck_enrollment_requests_status"),
        CheckConstraint(f"kind IN ({_KIND_VALUES})", name="ck_enrollment_requests_kind"),
        Index("ix_enrollment_requests_device_status", "device_id", "status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    device_id: Mapped[int] = mapped_column(
        ForeignKey("devices.id", ondelete="RESTRICT"), nullable=False
    )
    birth_cert_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    public_key_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    csr_pem: Mapped[str] = mapped_column(Text, nullable=False)  # public: no secrets in a request
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=EnrollmentStatus.PENDING.value
    )
    kind: Mapped[str] = mapped_column(
        String(12), nullable=False, server_default=RequestKind.ENROLLMENT.value
    )
    # The signed certificate (public), kept so the board can collect it. Set when status = issued.
    certificate_pem: Mapped[str | None] = mapped_column(Text, nullable=True)
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

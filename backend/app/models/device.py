"""The device registry: one row per physical box, independent of who owns it.

A *device* is the box (identity that never changes). A *vehicle* is a car someone
owns. Ownership is separate again (Phase 2). This file holds the device and its
certificates; the audit log is in audit_event.py.
"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class DeviceStatus(StrEnum):
    """Where a device is in its life. The values are what the database stores."""

    MANUFACTURED = "manufactured"  # made at the factory, no owner can claim it yet
    UNCLAIMED = "unclaimed"  # ready to be claimed with the code on its card
    ACTIVE = "active"  # claimed and in use
    STOLEN = "stolen"  # owner reported it stolen: transfers and resets blocked
    RETIRED = "retired"  # permanently out of service


class CertificatePurpose(StrEnum):
    """Which of the two identities a certificate is (see docs/PKI.md)."""

    BIRTH = "birth"  # from the factory; may only talk to the enrollment endpoint
    OPERATING = "operating"  # daily use; accepted by the broker and the device API


_PURPOSE_VALUES = ", ".join(f"'{p.value}'" for p in CertificatePurpose)

# A CHECK constraint (not a Postgres ENUM type): adding a status later is a simple
# constraint change, while changing an ENUM type is awkward and has bitten us before.
_STATUS_VALUES = ", ".join(f"'{s.value}'" for s in DeviceStatus)


class Device(Base):
    __tablename__ = "devices"
    __table_args__ = (CheckConstraint(f"status IN ({_STATUS_VALUES})", name="ck_devices_status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # Printed on the box, e.g. AGS-000123. Prototypes use their old id (esp-001).
    # The format is enforced by the factory API (step 1.3), not here.
    serial: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    hardware_revision: Mapped[str | None] = mapped_column(String(50), nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=DeviceStatus.MANUFACTURED.value
    )
    firmware_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    certificates: Mapped[list["DeviceCertificate"]] = relationship(back_populates="device")

    def __repr__(self) -> str:
        return f"<Device serial={self.serial} status={self.status}>"


class DeviceCertificate(Base):
    """A certificate issued to a device. A device can have several over time."""

    __tablename__ = "device_certificates"
    __table_args__ = (
        CheckConstraint("not_after > not_before", name="ck_device_certificates_validity"),
        CheckConstraint(f"purpose IN ({_PURPOSE_VALUES})", name="ck_device_certificates_purpose"),
        # Lower-case hex SHA-256, exactly 64 characters.
        CheckConstraint(
            "fingerprint_sha256 ~ '^[0-9a-f]{64}$'", name="ck_device_certificates_fingerprint"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # RESTRICT: a device with certificates can never be deleted by accident.
    device_id: Mapped[int] = mapped_column(
        ForeignKey("devices.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    purpose: Mapped[str] = mapped_column(String(20), nullable=False)
    cert_serial: Mapped[str] = mapped_column(String(64), nullable=False)
    fingerprint_sha256: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    not_before: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    not_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoke_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # SHA-256 of the certificate's public key (step 1.10): lets us refuse a renewal that reuses a key.
    # Empty for certificates registered before 1.10.
    public_key_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    device: Mapped["Device"] = relationship(back_populates="certificates")

    def __repr__(self) -> str:
        return f"<DeviceCertificate device_id={self.device_id} serial={self.cert_serial}>"

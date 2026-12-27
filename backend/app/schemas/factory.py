# app/schemas/factory.py: request and response shapes for /api/factory and /api/admin

from datetime import datetime
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, Field

from app.models.device import CertificatePurpose


class DeviceCreate(BaseModel):
    serial: str = Field(min_length=3, max_length=100)
    hardware_revision: str = Field(min_length=1, max_length=50)


class CertificateRegister(BaseModel):
    purpose: CertificatePurpose
    cert_serial: str = Field(min_length=1, max_length=64)
    # Lower-case hex SHA-256 of the certificate: how it is identified everywhere.
    fingerprint_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    not_before: AwareDatetime
    not_after: AwareDatetime


class StatusChange(BaseModel):
    status: Literal["unclaimed", "retired"]
    reason: str | None = Field(default=None, max_length=200)


class AdminStatusChange(BaseModel):
    """An administrator blocks (stolen), restores (active) or retires a board."""

    status: Literal["stolen", "active", "retired"]
    reason: str = Field(min_length=3, max_length=200)


class CertificateRevoke(BaseModel):
    reason: str = Field(min_length=3, max_length=200)


class CertificateOut(BaseModel):
    purpose: str
    cert_serial: str
    fingerprint_sha256: str
    not_before: datetime
    not_after: datetime
    revoked_at: datetime | None
    revoke_reason: str | None

    model_config = {"from_attributes": True}


class DeviceOut(BaseModel):
    serial: str
    hardware_revision: str | None
    status: str
    firmware_version: str | None
    created_at: datetime
    certificates: list[CertificateOut]

    model_config = {"from_attributes": True}


class AuditEventOut(BaseModel):
    id: int
    occurred_at: datetime
    actor_type: str
    actor_id: str | None
    action: str
    target_type: str | None
    target_id: str | None
    ip: str | None
    details: dict[str, Any]

    model_config = {"from_attributes": True}


class AuditPage(BaseModel):
    items: list[AuditEventOut]
    # Pass this as ?before_id= to get the next (older) page. None means there is no more.
    next_before_id: int | None

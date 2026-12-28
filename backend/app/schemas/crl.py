# app/schemas/crl.py: request and response shapes for /api/crl (step 1.6b)

from pydantic import AwareDatetime, BaseModel, Field


class CrlUpload(BaseModel):
    pem: str = Field(min_length=100, max_length=2_100_000)


class RevokedCertificateOut(BaseModel):
    cert_serial: str  # the certificate number in hex, exactly as the issuing tool registered it
    device_serial: str
    revoked_at: AwareDatetime
    not_after: AwareDatetime


class RevokedListOut(BaseModel):
    generated_at: AwareDatetime  # the SERVER's clock: the signer compares it with its own
    certificates: list[RevokedCertificateOut]
    skipped_invalid: int  # registered with a number that is not hex: cannot go on a list


class CrlPublishedOut(BaseModel):
    created: bool  # False = this exact list was already stored (a retry)
    issuer: str
    number: int
    revoked_count: int
    this_update: AwareDatetime
    next_update: AwareDatetime


class CrlIssuerStatus(BaseModel):
    subject: str
    fingerprint: str
    has_list: bool
    number: int | None = None
    this_update: AwareDatetime | None = None
    next_update: AwareDatetime | None = None
    days_left: float | None = None
    revoked_count: int | None = None


class CrlStatusOut(BaseModel):
    generated_at: AwareDatetime
    issuers: list[CrlIssuerStatus]
    # Certificates revoked in the registry but not yet on the newest list: sign a new list.
    pending_revocations: int
    oldest_days_left: float | None

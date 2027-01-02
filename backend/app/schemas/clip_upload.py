# app/schemas/clip_upload.py

from datetime import datetime

from pydantic import BaseModel, Field

from app.models.clip_upload import ClipUploadStatus
from app.schemas.camera_media import CameraMediaResponse
from app.services.clip_storage import CLIP_ID_PATTERN


class ClipStartRequest(BaseModel):
    client_clip_id: str = Field(pattern=CLIP_ID_PATTERN)  # camera-made unique id, e.g. a UUID
    trigger_reason: str | None = Field(default=None, max_length=100)
    recorded_at: datetime | None = None  # when the camera started recording


class ClipFinishRequest(BaseModel):
    total_segments: int = Field(ge=1)
    duration_seconds: float | None = Field(default=None, ge=0)
    # If true, join whatever arrived even when some segments are missing
    # (e.g. the camera lost power and can never produce the rest).
    allow_partial: bool = False


class ClipStatusResponse(BaseModel):
    client_clip_id: str
    status: ClipUploadStatus
    segments_received: list[int]  # indexes the server already has — resend only the others
    bytes_received: int
    total_segments: int | None = None
    media_id: int | None = None  # set once the clip is in the gallery
    media: CameraMediaResponse | None = None


class EnrollRequest(BaseModel):
    csr_pem: str = Field(min_length=100, max_length=4000)  # the board's certificate request (PEM)


class EnrollResponse(BaseModel):
    request_id: int
    status: str
    serial: str


class EnrollmentOut(BaseModel):
    """What the factory sees for each waiting request (public data only)."""

    request_id: int
    serial: str
    kind: str
    device_status: str
    csr_pem: str
    public_key_sha256: str
    created_at: datetime


class IssueRequest(BaseModel):
    certificate_pem: str = Field(min_length=100, max_length=4000)


class CollectResponse(BaseModel):
    """A board reading its own request: the certificate appears once the factory has signed it."""

    request_id: int
    kind: str
    status: str
    certificate_pem: str | None = None

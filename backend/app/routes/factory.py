# app/routes/factory.py: the provisioning PC's API (factory role only)
#
# Flow for one board: POST /devices -> (certificates are signed by tools/provision, step 1.4) ->
# POST /devices/{serial}/certificates (birth, then operating) -> POST /devices/{serial}/status.
# Every call is audited. Repeating a call after a network failure is safe.

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import require_role
from app.models.device import Device, DeviceStatus
from app.models.user import User, UserRole
from app.schemas.clip_upload import EnrollmentOut, IssueRequest
from app.schemas.factory import CertificateRegister, DeviceCreate, DeviceOut, StatusChange
from app.services import board_gate, device_registry, enrollment
from app.services.audit import client_ip
from app.services.device_registry import RegistryError

router = APIRouter()

factory_only = require_role(UserRole.FACTORY)


def _as_http(exc: RegistryError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


@router.post("/devices", response_model=DeviceOut, status_code=201)
def create_device(
    request: Request,
    response: Response,
    payload: DeviceCreate,
    user: User = Depends(factory_only),
    db: Session = Depends(get_db),
):
    try:
        outcome = device_registry.create_device(
            db,
            serial=payload.serial,
            hardware_revision=payload.hardware_revision,
            actor_id=user.id,
            ip=client_ip(request),
        )
    except RegistryError as exc:
        raise _as_http(exc) from exc
    db.commit()
    if not outcome.created:
        response.status_code = 200  # the same device was already registered: nothing changed
    return outcome.device


@router.get("/devices/{serial}", response_model=DeviceOut)
def get_device(
    serial: str,
    user: User = Depends(factory_only),
    db: Session = Depends(get_db),
):
    try:
        return device_registry.get_device(db, serial)
    except RegistryError as exc:
        raise _as_http(exc) from exc


@router.post("/devices/{serial}/certificates", response_model=DeviceOut, status_code=201)
def register_certificate(
    serial: str,
    request: Request,
    response: Response,
    payload: CertificateRegister,
    user: User = Depends(factory_only),
    db: Session = Depends(get_db),
):
    try:
        outcome = device_registry.register_certificate(
            db,
            serial=serial,
            purpose=payload.purpose,
            cert_serial=payload.cert_serial,
            fingerprint_sha256=payload.fingerprint_sha256,
            not_before=payload.not_before,
            not_after=payload.not_after,
            actor_id=user.id,
            ip=client_ip(request),
        )
    except RegistryError as exc:
        raise _as_http(exc) from exc
    db.commit()
    if not outcome.created:
        response.status_code = 200
    return outcome.device


@router.post("/devices/{serial}/status", response_model=DeviceOut)
def change_status(
    serial: str,
    request: Request,
    payload: StatusChange,
    user: User = Depends(factory_only),
    db: Session = Depends(get_db),
):
    try:
        outcome = device_registry.change_status(
            db,
            serial=serial,
            new_status=DeviceStatus(payload.status),
            reason=payload.reason,
            actor_id=user.id,
            ip=client_ip(request),
        )
    except RegistryError as exc:
        raise _as_http(exc) from exc
    db.commit()
    board_gate.gate.invalidate(serial)  # the backend's own check forgets its old answer
    return outcome.device


@router.get("/enrollments", response_model=list[EnrollmentOut])
def waiting_enrollments(user: User = Depends(factory_only), db: Session = Depends(get_db)):
    """Certificate requests boards have sent and nobody has signed yet (oldest first)."""
    return [
        {
            "request_id": row.id,
            "serial": device.serial,
            "kind": row.kind,
            "device_status": device.status,
            "csr_pem": row.csr_pem,
            "public_key_sha256": row.public_key_fingerprint,
            "created_at": row.created_at,
        }
        for row, device in enrollment.pending(db)
    ]


@router.post("/enrollments/{request_id}/issue", response_model=EnrollmentOut)
def issue_enrollment(
    request_id: int,
    payload: IssueRequest,
    request: Request,
    response: Response,
    user: User = Depends(factory_only),
    db: Session = Depends(get_db),
):
    """
    Hand back the operating certificate signed for a waiting request (step 1.10). The server
    checks it completely (our CA signed it, for this board, for the key the board sent, within the
    allowed lifetime) and only then records it, so the board can collect it.
    """
    try:
        row, created = enrollment.issue(
            db,
            request_id=request_id,
            certificate_pem=payload.certificate_pem,
            actor_id=user.id,
            ip=client_ip(request),
        )
        serial = db.get(Device, row.device_id).serial  # type: ignore[union-attr]
    except RegistryError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    db.commit()
    board_gate.gate.invalidate(serial)
    if not created:
        response.status_code = 200
    return {
        "request_id": row.id,
        "serial": serial,
        "kind": row.kind,
        "device_status": db.get(Device, row.device_id).status,  # type: ignore[union-attr]
        "csr_pem": row.csr_pem,
        "public_key_sha256": row.public_key_fingerprint,
        "created_at": row.created_at,
    }

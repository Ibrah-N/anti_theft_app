# app/routes/crl.py: revocation lists (step 1.6b). Factory and admin accounts only.
#
# The provisioning computer reads the revoked certificates, signs a list with the Operating CA key
# (which never leaves it) and uploads the result here. The server checks and stores it; it cannot
# sign anything itself.

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import require_role
from app.models.user import User, UserRole
from app.schemas.crl import CrlPublishedOut, CrlStatusOut, CrlUpload, RevokedListOut
from app.services import crl_registry
from app.services.audit import client_ip
from app.services.device_registry import RegistryError

router = APIRouter()
signer_only = require_role(UserRole.FACTORY, UserRole.ADMIN)


def _as_http(exc: RegistryError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


@router.get("/revoked", response_model=RevokedListOut)
def revoked(user: User = Depends(signer_only), db: Session = Depends(get_db)):
    """Operating certificates that are revoked and not yet expired: what a new list must contain."""
    return crl_registry.revoked_certificates(db)


@router.get("/status", response_model=CrlStatusOut)
def status(user: User = Depends(signer_only), db: Session = Depends(get_db)):
    try:
        return crl_registry.status(db)
    except RegistryError as exc:
        raise _as_http(exc) from exc


@router.post("", response_model=CrlPublishedOut)
def upload(
    request: Request,
    payload: CrlUpload,
    user: User = Depends(signer_only),
    db: Session = Depends(get_db),
):
    try:
        row, created = crl_registry.publish(
            db, pem=payload.pem, uploader_id=user.id, ip=client_ip(request)
        )
    except RegistryError as exc:
        raise _as_http(exc) from exc
    db.commit()
    return {
        "created": created,
        "issuer": row.issuer_subject,
        "number": row.crl_number,
        "revoked_count": row.revoked_count,
        "this_update": row.this_update,
        "next_update": row.next_update,
    }
